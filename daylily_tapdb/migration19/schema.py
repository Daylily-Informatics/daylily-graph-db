"""Release SQL. Choose changes from packaged definitions and the installed ledger."""

from __future__ import annotations

import re

from sqlalchemy import text

from daylily_tapdb import __version__
from daylily_tapdb.audit_storage import (
    audit_writer_install_sql,
    enforce_audit_read_grants,
    grant_audit_sequences,
)
from daylily_tapdb.identity_inventory import quote_identifier
from daylily_tapdb.migration_identity import (
    _apply_operator_context,
    _migration_assets,
    _strip_transaction_control,
    _tracking_rows,
)
from daylily_tapdb.runtime_catalog_contract import _FUNCTION, _asset_path

from .state import RecoveryError

BASE = "20261213_150000_versioned_meridian_issuance.sql"
REFRESH = "20261215_120000_release_runtime.sql"
CURRENT_TEMPLATES = "20261216_180000_current_instance_templates.sql"
WRITER_REFERENCES = "20261221_040000_service_writer_references.sql"
_INDEX = re.compile(
    r"^CREATE (?:UNIQUE )?INDEX IF NOT EXISTS (?P<name>\w+)\s+ON (?P<table>\w+)[^;]+;",
    re.MULTILINE,
)
_TRIGGER = re.compile(
    r"^DROP TRIGGER IF EXISTS (\w+) ON (\w+);\s+CREATE TRIGGER \1\s+[^;]+;",
    re.MULTILINE,
)
_REQUIRED = {
    "idx_generic_instance_singleton_global",
    "idx_generic_instance_singleton_tenant",
    "idx_audit_lineage_parent_uid",
    "idx_audit_lineage_child_uid",
    "idx_baseline_lineage_parent_uid",
    "idx_baseline_lineage_child_uid",
}


def _shape(sql: str) -> str:
    # These six predicates contain only equality and null tests joined by AND.
    # Normalize PostgreSQL's deparser spelling, preserving literal values.
    sql = re.sub(r"(?i)\bIF NOT EXISTS\b|\bUSING btree\b|::text\b", "", sql)
    return re.sub(r"\s+|[();]", "", sql.replace(" true", " TRUE"))


def index_changes(connection, schema: str, fresh: str) -> dict[str, str]:
    """Plan same-name replacements, keeping healthy, equivalent indexes intact."""
    desired = {m["name"]: m for m in _INDEX.finditer(fresh) if m["name"] in _REQUIRED}
    if desired.keys() != _REQUIRED:
        raise RecoveryError("Incomplete packaged index definitions")
    installed = connection.execute(
        text("""
        SELECT idx.relname AS name, tab.relname AS relation,
               i.indisready AND i.indisvalid AS usable, pg_get_indexdef(i.indexrelid) AS ddl
        FROM pg_catalog.pg_index i
        JOIN pg_catalog.pg_class idx ON idx.oid=i.indexrelid
        JOIN pg_catalog.pg_class tab ON tab.oid=i.indrelid
        JOIN pg_catalog.pg_namespace n ON n.oid=tab.relnamespace
        WHERE n.nspname=:schema AND idx.relname=ANY(:names)
    """),
        {"schema": schema, "names": sorted(desired)},
    ).mappings()
    changes = {name: m[0].replace("IF NOT EXISTS ", "") for name, m in desired.items()}
    for row in installed:
        name = row["name"]
        if row["relation"] != desired[name]["table"]:
            raise RecoveryError(
                f"Managed index name is in use by another table: {name}"
            )
        ddl = (
            row["ddl"]
            .replace(f" ON {quote_identifier(schema)}.", " ON ")
            .replace(f" ON {schema}.", " ON ")
        )
        if row["usable"] and _shape(ddl) == _shape(changes[name]):
            del changes[name]
        else:
            changes[name] = (
                f"DROP INDEX {quote_identifier(schema)}.{quote_identifier(name)};\n"
                + changes[name]
            )
    return changes


def require_base(connection, target: dict) -> set[str]:
    _apply_operator_context(connection, target)
    names = {r["filename"] for r in _tracking_rows(connection)}
    if BASE not in names:
        raise RecoveryError(
            "Complete the native December issuance baseline with the outgoing operator first"
        )
    return names


def release_plan(connection, target: dict) -> tuple[dict, list[str]]:
    """Only incremental SQL on native installations. Never replay historical data repairs."""
    names = require_base(connection, target)
    schema = _asset_path("tapdb_schema.sql")
    assets = _migration_assets(schema.parent / "migrations", applied_names=names)
    managed = next((a for a in assets if a["filename"] == REFRESH), None)
    if managed is None:
        raise RecoveryError("Missing managed release SQL")
    fresh = schema.read_text(encoding="utf-8")
    changes = index_changes(connection, target["schema_name"], fresh)
    # A new release or a changed expanded include schedules the managed bundle
    # even when the old migration filename is present. One-shot DML is separate.
    revision = f"managed/{__version__}/{managed['sha256']}"
    pending = []
    statements = []
    for asset in assets:
        name = asset["filename"]
        if name <= BASE or name in names or name == REFRESH:
            continue
        if asset["allowed_transformations"] or asset["allowed_new_rows"]:
            raise RecoveryError(
                f"Use the release-specific data transformation for {name}"
            )
        pending.append(name)
        # The same canonical assets serve db schema migrate and the managed
        # refresh below. Apply them only once in this transaction.
        if name not in (CURRENT_TEMPLATES, WRITER_REFERENCES):
            statements.append(_strip_transaction_control(asset["expanded_source"]))
    if revision not in names or REFRESH not in names or pending:
        if REFRESH not in names:
            pending.append(REFRESH)
        if revision not in names:
            pending.append(revision)
        # As on a fresh install, the later RLS and dedicated allocator
        # definitions own any signatures they replace in the base schema.
        bundle = managed["expanded_source"]
        overrides = {(m["name"], m["arguments"]) for m in _FUNCTION.finditer(bundle)}
        routines = [
            m[0]
            for m in _FUNCTION.finditer(fresh)
            if (m["name"], m["arguments"]) not in overrides
        ]
        triggers = [m[0] for m in _TRIGGER.finditer(fresh)]
        if not triggers:
            raise RecoveryError("Missing managed trigger definitions")
        statements.extend([*routines, bundle, *triggers])
    statements.extend(changes.values())
    return {
        "release": __version__,
        "migrations": pending,
        "indexes": list(changes),
        "status": "apply" if statements else "current",
    }, statements


def install(connection, target: dict, planned: dict) -> dict:
    decision, statements = release_plan(connection, target)
    if decision != planned:
        raise RecoveryError(
            "The installed SQL plan changed. Replan under the writer controls."
        )
    for sql in statements:
        connection.exec_driver_sql(sql.replace("%", "%%"))
    for name in decision["migrations"]:
        connection.execute(
            text("INSERT INTO _tapdb_migrations(filename) VALUES (:name)"),
            {"name": name},
        )
    return {**decision, "status": "applied" if statements else "current"}


def restore_grants(connection, cfg: dict) -> None:
    """Restore deliberate denials and constrained audit ownership after --no-acl."""
    database, schema = cfg["database"], cfg["schema_name"]
    for routine in (
        "tapdb_resolve_user_authorization(bigint)",
        "tapdb_can_register_object_reference(jsonb)",
    ):
        connection.exec_driver_sql(
            f"REVOKE EXECUTE ON FUNCTION {quote_identifier(schema)}.{routine} FROM PUBLIC"
        )
    connection.exec_driver_sql(
        audit_writer_install_sql(database, schema, cfg["operator_user"]).replace(
            "%", "%%"
        )
    )
    grant_audit_sequences(connection, database=database, schema=schema)
    enforce_audit_read_grants(
        connection, database=database, schema=schema, defer_runtime_grants=True
    )
