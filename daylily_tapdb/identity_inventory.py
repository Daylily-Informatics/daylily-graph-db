"""Read-only, catalog-complete preservation evidence for explicit PostgreSQL targets.

Captures do not initialise TapDB or assume a current schema. The caller supplies
an already active REPEATABLE READ (or SERIALIZABLE) transaction. Content is
streamed and hashed; receipt size and individual row size have hard bounds.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

LEGACY_INVENTORY_VERSION = "tapdb-identity-inventory/v1"
INVENTORY_VERSION = "tapdb-identity-inventory/v2"
CONVERSION_VERSION = "tapdb-identity-conversion/v1"
MAX_ROWS = 250_000
MAX_ROW_BYTES = 8 * 1024 * 1024
MAX_RECEIPT_BYTES = 128 * 1024 * 1024
MAX_AUDIT_SOURCE_BYTES = 16 * 1024**3
_TARGET_FIELDS = (
    "engine_type",
    "host",
    "port",
    "database",
    "schema_name",
    "config_identity",
    "domain_code",
    "owner_repo_name",
)
_IDENTITY_COLUMNS = frozenset(
    {
        "uid",
        "id",
        "euid",
        "euid_prefix",
        "euid_seq",
        "euid_spec_version",
        "euid_site",
        "euid_registry_revision",
        "tenant_id",
        "domain_code",
        "issuer_app_code",
        "machine_uuid",
        "identity_key",
        "created_dt",
        "created_at",
        "changed_at",
        "received_dt",
        "mapped_dt",
        "instance_prefix",
        "event_id",
        "old_outbox_id",
        "old_event_id",
        "source_sha256",
        "message_euid_seq",
        "parent_instance_uid",
        "child_instance_uid",
        "relationship_type",
        "rel_table_name",
        "rel_table_uid_fk",
        "rel_table_euid_fk",
        "category",
        "type",
        "subtype",
        "version",
        "polymorphic_discriminator",
        "attempt_no",
        "attempt_started_dt",
        "claim_token",
        "destination",
        "dedupe_key",
    }
)
_DISPLAY_IDENTITIES = _IDENTITY_COLUMNS - {
    "identity_key",
    "destination",
    "dedupe_key",
    "claim_token",
}


class IdentityInventoryError(ValueError):
    """Identity evidence is incomplete, inconsistent, or unsafe to compare."""


@dataclass(frozen=True)
class InventoryLimits:
    """Explicit finite resource policy, recorded with identity evidence."""

    max_rows: int = MAX_ROWS
    max_row_bytes: int = MAX_ROW_BYTES
    max_receipt_bytes: int = MAX_RECEIPT_BYTES
    max_audit_source_bytes: int = MAX_AUDIT_SOURCE_BYTES

    def __post_init__(self) -> None:
        for name, value in asdict(self).items():
            if type(value) is not int or not 1 <= value <= 2**63 - 1:
                raise IdentityInventoryError(
                    f"inventory_limits.{name} must be a positive 64-bit integer"
                )

    @classmethod
    def parse(cls, value: Any = None) -> InventoryLimits:
        if isinstance(value, cls):
            return value
        defaults = dict(
            max_rows=MAX_ROWS,
            max_row_bytes=MAX_ROW_BYTES,
            max_receipt_bytes=MAX_RECEIPT_BYTES,
            max_audit_source_bytes=MAX_AUDIT_SOURCE_BYTES,
        )
        if value is None:
            return cls(**defaults)
        if not isinstance(value, Mapping) or set(value) - set(defaults):
            raise IdentityInventoryError(
                "inventory_limits allows max_rows, max_row_bytes, max_receipt_bytes and max_audit_source_bytes"
            )
        return cls(**(defaults | dict(value)))

    def as_mapping(self) -> dict[str, int]:
        """Keep the receipt shape stable when the audit cap uses its default."""
        limits = asdict(self)
        if self.max_audit_source_bytes == MAX_AUDIT_SOURCE_BYTES:
            del limits["max_audit_source_bytes"]
        return limits


class InventoryLimitExceededError(IdentityInventoryError):
    """Sanitized resource diagnostic; never includes source row contents."""

    def __init__(
        self,
        *,
        table: str,
        processed_rows: int,
        accumulated_bytes: int,
        attempted_bytes: int,
        limit_name: str,
        configured_value: int,
        attempted_value: int,
        phase: str = "identity.capture",
    ) -> None:
        self.diagnostics = dict(
            phase=phase,
            table=table,
            processed_rows=processed_rows,
            accumulated_bytes=accumulated_bytes,
            attempted_bytes=attempted_bytes,
            limit_name=limit_name,
            configured_value=configured_value,
            attempted_value=attempted_value,
        )
        super().__init__(
            "Identity inventory limit exceeded: " + canonical_json(self.diagnostics)
        )


def with_inventory_limits(
    target: Mapping[str, Any], inventory: Mapping[str, Any]
) -> dict[str, Any]:
    """Retain reviewed limits across restore/migration, rejecting policy drift.

    Existing v1 receipts without a limits field have the original v1 constants.
    Limits are resource policy, not part of the physical database identity.
    """
    from daylily_tapdb.audit_inventory import LEGACY_VERSION, MODE, VERSION

    mode = inventory.get("inventory_mode")
    declared = inventory.get("schema_version")
    if declared in (LEGACY_INVENTORY_VERSION, LEGACY_VERSION):
        target = dict(target, inventory_evidence_version=declared)
    if mode is not None:
        if mode != MODE or declared not in (LEGACY_VERSION, VERSION):
            raise IdentityInventoryError("Invalid compact inventory format")
        if target.get("inventory_mode", mode) != mode:
            raise IdentityInventoryError(
                "Configured inventory_mode differs from receipt"
            )
        target = dict(target, inventory_mode=mode)
    elif "inventory_mode" in target:
        raise IdentityInventoryError("Inventory mode differs from reviewed receipt")
    expected = InventoryLimits.parse(inventory.get("limits"))
    if (
        "inventory_limits" in target
        and InventoryLimits.parse(target["inventory_limits"]) != expected
    ):
        raise IdentityInventoryError(
            "Configured inventory_limits differ from the reviewed receipt"
        )
    if "limits" not in inventory and "inventory_limits" not in target:
        return dict(target)
    return dict(target, inventory_limits=expected.as_mapping())


def quote_identifier(value: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise IdentityInventoryError("An explicit nonempty SQL identifier is required")
    return '"' + value.replace('"', '""') + '"'


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def content_hash(value: Any) -> str:
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(
        sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    for chunk in encoder.iterencode(value):
        digest.update(chunk.encode("utf-8"))
    return digest.hexdigest()


class _DecimalToken(str):
    """An exact numeric token constructed only by the JSON decoder."""


def _evidence_json(value: Any) -> str:
    """Preserve PostgreSQL numeric text as a JSON number, including scale."""
    if isinstance(value, _DecimalToken):
        return str(value)
    if isinstance(value, dict):
        return (
            "{"
            + ",".join(
                canonical_json(key) + ":" + _evidence_json(value[key])
                for key in sorted(value)
            )
            + "}"
        )
    if isinstance(value, list):
        return "[" + ",".join(_evidence_json(item) for item in value) + "]"
    return canonical_json(value)


def _evidence_hash(value: Any) -> str:
    return hashlib.sha256(_evidence_json(value).encode("utf-8")).hexdigest()


class _TableRowEvidence:
    """Hash each field once, sharing repeated evidence across adjacent rows.

    A full receipt retains every row. Reuse its column names and repeated
    digest strings without building a second index of all observed values.
    Only the preceding row's encoded fields are kept for comparison.
    """

    def __init__(self) -> None:
        self._labels: dict[str, tuple[str, bytes]] = {}
        self._previous: dict[str, tuple[bytes, str]] = {}

    def encode(self, values: dict[str, Any]) -> dict[str, Any]:
        fields: dict[str, tuple[bytes, str]] = {}
        columns: dict[str, str] = {}
        identity: dict[str, Any] = {}
        digest = hashlib.sha256(b"{")
        for index, key in enumerate(sorted(values)):
            if key not in self._labels:
                self._labels[key] = (key, canonical_json(key).encode("utf-8") + b":")
            column, label = self._labels[key]
            value = values[key]
            encoded = _evidence_json(value).encode("utf-8")
            if index:
                digest.update(b",")
            digest.update(label)
            digest.update(encoded)
            previous = self._previous.get(column)
            if previous is not None and previous[0] == encoded:
                fields[column] = previous
            else:
                fields[column] = (encoded, hashlib.sha256(encoded).hexdigest())
            columns[column] = fields[column][1]
            if column in _DISPLAY_IDENTITIES or column.endswith(
                ("_uid", "_euid", "_uuid")
            ):
                identity[column] = value
        digest.update(b"}")
        self._previous = fields
        return {
            "sha256": digest.hexdigest(),
            "count": 1,
            "columns": columns,
            "identity": identity,
        }


def _evidence_versions(compact: bool) -> tuple[str, str]:
    from daylily_tapdb import audit_inventory as audit

    if compact:
        return audit.VERSION, audit.LEGACY_VERSION
    return INVENTORY_VERSION, LEGACY_INVENTORY_VERSION


def seal_receipt(payload: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(payload)
    result.pop("sha256", None)
    result["sha256"] = content_hash(result)
    return result


def validate_receipt(payload: Mapping[str, Any], version: str) -> None:
    if not isinstance(payload, Mapping) or payload.get("schema_version") != version:
        raise IdentityInventoryError(f"Expected receipt format {version}")
    if payload.get("sha256") != seal_receipt(payload)["sha256"]:
        raise IdentityInventoryError("Receipt checksum mismatch")


def validate_target(target: Mapping[str, Any], schema_name: str) -> dict[str, Any]:
    if not isinstance(target, Mapping):
        raise IdentityInventoryError("An explicit physical/config target is required")
    for field in _TARGET_FIELDS:
        value = target.get(field)
        if (
            isinstance(value, bool)
            or not isinstance(value, (str, int))
            or not str(value).strip()
        ):
            raise IdentityInventoryError(f"Explicit target.{field} is required")
    port = target["port"]
    if not str(port).isdigit() or not 1 <= int(port) <= 65535:
        raise IdentityInventoryError("target.port must be a valid TCP port")
    if target["schema_name"] != schema_name:
        raise IdentityInventoryError("Target schema does not match inventory schema")
    if not str(target["config_identity"]).startswith("/"):
        raise IdentityInventoryError(
            "target.config_identity must be an absolute config path"
        )
    quote_identifier(schema_name)
    result = {
        field: int(port) if field == "port" else str(target[field])
        for field in _TARGET_FIELDS
    }
    if "server_port" in target:
        server_port = target["server_port"]
        if (
            isinstance(server_port, bool)
            or not str(server_port).isdigit()
            or not 1 <= int(server_port) <= 65535
        ):
            raise IdentityInventoryError(
                "Explicit target.server_port must be a valid TCP port"
            )
        result["server_port"] = int(server_port)
    return result


def physical_target(
    connection: Connection, target: Mapping[str, Any]
) -> dict[str, Any]:
    """Bind configured identity to the authenticated physical connection."""
    url = connection.engine.url
    if (
        url.database != target["database"]
        or url.host != target["host"]
        or url.port != target["port"]
    ):
        raise IdentityInventoryError(
            "Connection does not match the explicit physical target"
        )
    row = (
        connection.execute(
            text(
                "SELECT current_database() AS database, d.oid::bigint AS database_oid, "
                "inet_server_addr()::text AS server_address, inet_server_port() AS server_port "
                "FROM pg_database d WHERE d.datname = current_database()"
            )
        )
        .mappings()
        .one()
    )
    if row["database"] != target["database"] or row["server_port"] != target.get(
        "server_port", target["port"]
    ):
        raise IdentityInventoryError(
            "Server does not match the explicit physical target"
        )
    return dict(row)


def require_snapshot(connection: Connection) -> None:
    if not connection.in_transaction() or connection.get_isolation_level() not in {
        "REPEATABLE READ",
        "SERIALIZABLE",
    }:
        raise IdentityInventoryError(
            "Capture requires an active REPEATABLE READ or SERIALIZABLE transaction"
        )
    connection.execute(text("SET LOCAL TimeZone = 'UTC'"))
    connection.execute(text("SET LOCAL DateStyle = 'ISO, YMD'"))
    connection.execute(text("SET LOCAL IntervalStyle = 'iso_8601'"))


@contextmanager
def catalog_capture_context(connection: Connection, *, schema_name: str):
    """Use stable catalog qualification, restoring the caller's search path."""
    from daylily_tapdb.security_context import operator_role_assertion_sql

    require_snapshot(connection)
    # An ordinary Aurora owner requires an unrestricted verified owner policy
    # and no applicable restrictive policy on every FORCE-RLS table.
    connection.execute(text(operator_role_assertion_sql(schema_name=schema_name)))
    connection.execute(text("SET LOCAL row_security = on"))
    previous = connection.execute(
        text("SELECT current_setting('search_path')")
    ).scalar_one()
    connection.execute(text("SET LOCAL search_path = pg_catalog"))
    try:
        yield
    except BaseException:
        try:
            connection.execute(
                text("SELECT set_config('search_path', :value, true)"),
                {"value": previous},
            )
        except DBAPIError:
            # A failed SQL statement may have aborted the caller's transaction;
            # retain that original error. PostgreSQL restores LOCAL settings on rollback.
            pass
        raise
    else:
        connection.execute(
            text("SELECT set_config('search_path', :value, true)"), {"value": previous}
        )


def catalog_tables(connection: Connection, schema_name: str) -> list[dict[str, Any]]:
    schema = connection.execute(
        text("SELECT oid FROM pg_namespace WHERE nspname=:schema"),
        {"schema": schema_name},
    ).scalar_one_or_none()
    if schema is None:
        raise IdentityInventoryError(f"Schema does not exist: {schema_name}")
    rows = connection.execute(
        text(
            "SELECT c.oid::bigint AS oid, c.relname AS name, c.relkind AS kind, "
            "pg_get_userbyid(c.relowner) AS owner, c.relrowsecurity AS rls_enabled, "
            "c.relforcerowsecurity AS rls_forced, c.relispartition AS is_partition "
            "FROM pg_class c WHERE c.relnamespace=:schema AND c.relkind IN ('r','p','f') "
            "ORDER BY c.relname"
        ),
        {"schema": schema},
    ).mappings()
    return [dict(row) for row in rows]


def is_lineage_endpoint_projection(table: str, column: Mapping[str, Any]) -> bool:
    """Recognize only the two stored PG projections of a retained lineage state."""
    keys = {
        "lineage_parent_uid": "parent_instance_uid",
        "lineage_child_uid": "child_instance_uid",
    }
    if (
        column.get("name") not in keys
        or column.get("generated") != "s"
        or column.get("data_type") != "text"
        or column.get("identity") != ""
    ):
        return False
    key = keys[column["name"]]
    # pg_get_expr() prints explicit casts and represents IN as ANY. Preserve
    # every operand and cast, allowing only formatting whitespace to vary.
    lineage = "(rel_table_name = 'generic_instance_lineage'::text)"
    if table == "audit_log":
        condition = (
            f"({lineage} AND ((json_addl ->> 'format'::text) = ANY "
            "(ARRAY['tapdb.revision/v1'::text, 'tapdb.adoption/v1'::text])))"
        )
        source = f"((json_addl -> 'after'::text) ->> '{key}'::text)"
    elif table == "tapdb_history_baseline":
        condition = lineage
        source = f"(state ->> '{key}'::text)"
    else:
        return False
    expression = " ".join((column.get("default") or "").split())
    return expression == f"CASE WHEN {condition} THEN {source} ELSE NULL::text END"


def catalog_columns(connection: Connection, oid: int) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in connection.execute(
            text(
                "SELECT a.attname AS name, format_type(a.atttypid,a.atttypmod) AS data_type, "
                "NOT a.attnotnull AS nullable, pg_get_expr(d.adbin,d.adrelid) AS default, "
                "a.attidentity AS identity, a.attgenerated AS generated, a.attnum AS position, "
                "coll.collname AS collation FROM pg_attribute a "
                "LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum "
                "LEFT JOIN pg_collation coll ON coll.oid=a.attcollation "
                "WHERE a.attrelid=:oid AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum"
            ),
            {"oid": oid},
        ).mappings()
    ]


def catalog_dependencies(connection: Connection, oid: int) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in connection.execute(
            text(
                "SELECT DISTINCT d.deptype AS kind, "
                "CASE WHEN depowner.oid IS NOT NULL THEN 'TOAST storage for ' || "
                "pg_describe_object('pg_class'::regclass,depowner.oid,0) ELSE "
                "pg_describe_object(d.classid,d.objid,d.objsubid) END AS dependent, "
                "CASE WHEN refowner.oid IS NOT NULL THEN 'TOAST storage for ' || "
                "pg_describe_object('pg_class'::regclass,refowner.oid,0) ELSE "
                "pg_describe_object(d.refclassid,d.refobjid,d.refobjsubid) END AS referenced "
                "FROM pg_depend d "
                "LEFT JOIN pg_class depowner ON d.classid='pg_class'::regclass AND depowner.reltoastrelid=d.objid "
                "LEFT JOIN pg_class refowner ON d.refclassid='pg_class'::regclass AND refowner.reltoastrelid=d.refobjid "
                "WHERE (d.classid='pg_class'::regclass AND d.objid=:oid) "
                "OR (d.refclassid='pg_class'::regclass AND d.refobjid=:oid) "
                "ORDER BY kind,dependent,referenced"
            ),
            {"oid": oid},
        ).mappings()
    ]


def _metadata(connection: Connection, table: Mapping[str, Any]) -> dict[str, Any]:
    oid = table["oid"]
    columns = catalog_columns(connection, oid)
    constraints = [
        dict(row)
        for row in connection.execute(
            text(
                "SELECT c.conname AS name, c.contype AS kind, pg_get_constraintdef(c.oid,true) AS definition, "
                "c.convalidated AS validated, ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY "
                "k(num,ord) JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.num "
                "ORDER BY k.ord) AS columns, rn.nspname AS referenced_schema, rc.relname AS referenced_table, "
                "ARRAY(SELECT a.attname FROM unnest(c.confkey) WITH ORDINALITY k(num,ord) "
                "JOIN pg_attribute a ON a.attrelid=c.confrelid AND a.attnum=k.num ORDER BY k.ord) AS referenced_columns "
                "FROM pg_constraint c LEFT JOIN pg_class rc ON rc.oid=c.confrelid "
                "LEFT JOIN pg_namespace rn ON rn.oid=rc.relnamespace "
                "WHERE c.conrelid=:oid ORDER BY c.conname"
            ),
            {"oid": oid},
        ).mappings()
    ]
    primary_key = [
        name
        for constraint in constraints
        if constraint["kind"] == "p"
        for name in constraint["columns"]
    ]
    immutable = set(primary_key)
    for constraint in constraints:
        if constraint["kind"] == "f":
            immutable.update(constraint["columns"])
    for column in columns:
        name = column["name"]
        if name in _IDENTITY_COLUMNS or name.endswith(("_uid", "_euid", "_uuid")):
            immutable.add(name)
    return {
        **{k: v for k, v in table.items() if k not in {"oid", "name"}},
        "columns": columns,
        "constraints": constraints,
        "indexes": [
            dict(row)
            for row in connection.execute(
                text(
                    "SELECT c.relname AS name, pg_get_indexdef(i.indexrelid) AS definition "
                    "FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid "
                    "WHERE i.indrelid=:oid ORDER BY c.relname"
                ),
                {"oid": oid},
            ).mappings()
        ],
        "triggers": [
            dict(row)
            for row in connection.execute(
                text(
                    "SELECT tgname AS name, pg_get_triggerdef(oid,true) AS definition, tgenabled AS enabled "
                    "FROM pg_trigger WHERE tgrelid=:oid AND NOT tgisinternal ORDER BY tgname"
                ),
                {"oid": oid},
            ).mappings()
        ],
        "policies": [
            dict(row)
            for row in connection.execute(
                text(
                    "SELECT polname AS name, polcmd AS command, polpermissive AS permissive, "
                    "pg_get_expr(polqual,polrelid) AS using, pg_get_expr(polwithcheck,polrelid) AS with_check "
                    "FROM pg_policy WHERE polrelid=:oid ORDER BY polname"
                ),
                {"oid": oid},
            ).mappings()
        ],
        "dependencies": catalog_dependencies(connection, oid),
        "primary_key": primary_key,
        "immutable_columns": sorted(immutable),
    }


def _capture_identity_inventory(
    connection: Connection,
    *,
    schema_name: str,
    target: Mapping[str, Any],
    limits: InventoryLimits | Mapping[str, Any] | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Capture all physical table rows, identities, and catalog dependencies."""
    from daylily_tapdb import audit_inventory as audit

    mode = target.get("inventory_mode")
    if mode is not None:
        audit.validate_mode(mode)
    versions = _evidence_versions(mode is not None)
    version = target.get("inventory_evidence_version", versions[0])
    if version not in versions:
        raise IdentityInventoryError("Unsupported identity evidence version")
    legacy = version == versions[1]
    explicit_limits = (
        mode is not None or limits is not None or "inventory_limits" in target
    )
    policy = InventoryLimits.parse(
        limits if limits is not None else target.get("inventory_limits")
    )
    target = validate_target(target, schema_name)
    require_snapshot(connection)
    physical = physical_target(connection, target)
    tables: dict[str, Any] = {}
    receipt_bytes = 0
    total_rows = 0
    largest_source_row_bytes = 0
    for table in catalog_tables(connection, schema_name):
        if table["kind"] == "f":
            raise IdentityInventoryError(
                "Foreign tables cannot provide a local consistent snapshot"
            )
        name = table["name"]
        if progress is not None:
            progress(f"Capturing identity inventory: {schema_name}.{name}")
        entry = _metadata(connection, table)
        if mode is not None and name == "audit_log":
            policy_roles = connection.execute(
                text(
                    "SELECT polname, ARRAY(SELECT CASE WHEN r=0 THEN 'PUBLIC' "
                    "ELSE pg_get_userbyid(r)::text END FROM unnest(polroles) r ORDER BY r) roles "
                    "FROM pg_policy WHERE polrelid=:oid ORDER BY polname"
                ),
                {"oid": table["oid"]},
            ).mappings()
            roles = {row["polname"]: row["roles"] for row in policy_roles}
            for item in entry["policies"]:
                item["roles"] = roles[item["name"]]
            summary = audit.capture(
                connection,
                legacy=legacy,
                schema=schema_name,
                entry=entry,
                limits=policy,
                processed_rows=total_rows,
                receipt_bytes=receipt_bytes,
            )
            total_rows += summary["row_count"]
            largest_source_row_bytes = max(
                largest_source_row_bytes, summary["largest_source_row_bytes"]
            )
            receipt_bytes += len(canonical_json(summary).encode("utf-8"))
            if receipt_bytes > policy.max_receipt_bytes:
                raise IdentityInventoryError("Compact inventory receipt limit exceeded")
            entry.update(
                audit_digest=summary,
                row_count=summary["row_count"],
                content_sha256=summary["raw_sha256"],
            )
            tables[name] = entry
            continue
        rows: dict[str, Any] = {}
        evidence = _TableRowEvidence()
        statement = text(
            f"SELECT to_jsonb(t)::text FROM ONLY {quote_identifier(schema_name)}.{quote_identifier(name)} t"
        )
        cursor = connection.execute(
            statement, execution_options={"stream_results": True, "yield_per": 256}
        )
        try:
            for (raw,) in cursor:
                raw_bytes = len(raw.encode("utf-8"))
                for limit_name, attempted in (
                    ("max_rows", total_rows + 1),
                    ("max_row_bytes", raw_bytes),
                ):
                    if attempted > getattr(policy, limit_name):
                        raise InventoryLimitExceededError(
                            table=name,
                            processed_rows=total_rows,
                            accumulated_bytes=receipt_bytes,
                            attempted_bytes=raw_bytes,
                            limit_name=limit_name,
                            configured_value=getattr(policy, limit_name),
                            attempted_value=attempted,
                        )
                total_rows += 1
                largest_source_row_bytes = max(largest_source_row_bytes, raw_bytes)
                values = json.loads(raw, parse_float=str if legacy else _DecimalToken)
                row = evidence.encode(values)
                key = (
                    _evidence_hash([values[column] for column in entry["primary_key"]])
                    if entry["primary_key"]
                    else row["sha256"]
                )
                if key in rows:
                    if entry["primary_key"]:
                        raise IdentityInventoryError(
                            f"Duplicate primary-key identity in {name}"
                        )
                    previous = rows[key]["count"]
                    extra = len(str(previous + 1)) - len(str(previous))
                    if receipt_bytes + extra > policy.max_receipt_bytes:
                        raise InventoryLimitExceededError(
                            table=name,
                            processed_rows=total_rows - 1,
                            accumulated_bytes=receipt_bytes,
                            attempted_bytes=receipt_bytes + extra,
                            limit_name="max_receipt_bytes",
                            configured_value=policy.max_receipt_bytes,
                            attempted_value=receipt_bytes + extra,
                        )
                    receipt_bytes += extra
                    rows[key]["count"] = previous + 1
                    continue
                attempted_bytes = (
                    receipt_bytes + len(canonical_json(row).encode("utf-8")) + len(key)
                )
                if attempted_bytes > policy.max_receipt_bytes:
                    raise InventoryLimitExceededError(
                        table=name,
                        processed_rows=total_rows - 1,
                        accumulated_bytes=receipt_bytes,
                        attempted_bytes=attempted_bytes,
                        limit_name="max_receipt_bytes",
                        configured_value=policy.max_receipt_bytes,
                        attempted_value=attempted_bytes,
                    )
                receipt_bytes = attempted_bytes
                rows[key] = row
        finally:
            cursor.close()
        entry.update(
            rows=rows,
            row_count=sum(row["count"] for row in rows.values()),
            content_sha256=content_hash(rows),
        )
        tables[name] = entry
    if mode is not None and "audit_log" not in tables:
        raise IdentityInventoryError("Explicit audit inventory requires audit_log")
    return seal_receipt(
        {
            "schema_version": version,
            **({"inventory_mode": mode} if mode is not None else {}),
            "schema_name": schema_name,
            "target": target,
            "physical_target": physical,
            **(
                {
                    "limits": policy.as_mapping(),
                    "usage": {
                        "rows": total_rows,
                        "evidence_bytes": receipt_bytes,
                        "largest_source_row_bytes": largest_source_row_bytes,
                    },
                }
                if explicit_limits
                else {}
            ),
            "tables": tables,
        }
    )


def capture_identity_inventory(
    connection: Connection,
    *,
    schema_name: str,
    target: Mapping[str, Any],
    limits: InventoryLimits | Mapping[str, Any] | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Capture all physical tables in a stable read-only catalog context."""
    with catalog_capture_context(connection, schema_name=schema_name):
        return _capture_identity_inventory(
            connection,
            schema_name=schema_name,
            target=target,
            limits=limits,
            progress=progress,
        )


def _column_change_allowed(
    old: str, new: str, key: str, contract: Mapping[str, Any]
) -> bool:
    kind = contract.get("kind")
    if kind == "null_or_empty_to_literal":
        if set(contract) != {"kind", "value"}:
            raise IdentityInventoryError(
                "Literal conversion requires exactly kind and value"
            )
        return old in {content_hash(None), content_hash("")} and new == content_hash(
            contract["value"]
        )
    if kind == "exact_value_hashes":
        if set(contract) != {"kind", "changes"} or not isinstance(
            contract["changes"], Mapping
        ):
            raise IdentityInventoryError("Exact conversion requires per-row changes")
        return contract["changes"].get(key) == {"before": old, "after": new}
    raise IdentityInventoryError("Unknown identity conversion contract")


def _null_reference_changes(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    conversion: Mapping[str, Any],
    *,
    table_name: str,
    column: str,
    contract: Mapping[str, Any],
) -> Mapping[str, Any]:
    """Prove a NULL reference fill using new persisted rows and catalog FKs.

    This is not an identity rewrite exemption: only an originally nullable,
    non-key UID reference can be filled, and every cell is bound to an exact
    newly persisted mapping and newly persisted target primary-key identity.
    """
    label = f"{table_name}.{column}"
    if (
        set(contract)
        != {
            "kind",
            "target_table",
            "target_column",
            "mapping_table",
            "mapping_source_column",
            "mapping_target_column",
            "changes",
        }
        or not isinstance(contract["changes"], Mapping)
        or not contract["changes"]
    ):
        raise IdentityInventoryError(
            f"NULL reference fill requires exact per-row mapping evidence: {label}"
        )
    original = before["tables"][table_name]
    current = after["tables"][table_name]
    attributes = [item for item in original["columns"] if item["name"] == column]
    if (
        column in _IDENTITY_COLUMNS
        or not column.endswith("_uid")
        or column in original["primary_key"]
        or column in current["primary_key"]
        or len(original["primary_key"]) != 1
        or len(attributes) != 1
        or attributes[0].get("nullable") is not True
        or attributes[0].get("identity") != ""
        or attributes[0].get("generated") != ""
    ):
        raise IdentityInventoryError(
            f"Intrinsic identities cannot use NULL reference fill: {label}"
        )
    names = [
        contract[field]
        for field in (
            "target_table",
            "target_column",
            "mapping_table",
            "mapping_source_column",
            "mapping_target_column",
        )
    ]
    if not all(isinstance(name, str) and name for name in names):
        raise IdentityInventoryError(
            f"NULL reference fill needs explicit table/column names: {label}"
        )
    target_name, target_column, mapping_name, mapping_source, mapping_target = names
    target = after["tables"].get(target_name)
    mapping = after["tables"].get(mapping_name)
    if (
        target_name == table_name
        or mapping_name in {table_name, target_name}
        or target is None
        or mapping is None
        or target["primary_key"] != [target_column]
        or mapping["primary_key"] != [mapping_source]
    ):
        raise IdentityInventoryError(
            f"NULL reference fill needs distinct target/mapping primary-key tables: {label}"
        )
    for referenced_table, local_column in (
        (current, column),
        (mapping, mapping_target),
    ):
        dependencies = [
            item
            for item in referenced_table["constraints"]
            if item["kind"] == "f" and local_column in item["columns"]
        ]
        if len(dependencies) != 1 or any(
            dependencies[0].get(field) != expected
            for field, expected in {
                "columns": [local_column],
                "validated": True,
                "referenced_schema": after["schema_name"],
                "referenced_table": target_name,
                "referenced_columns": [target_column],
            }.items()
        ):
            raise IdentityInventoryError(
                f"NULL reference fill lacks an exact validated FK dependency: {label}"
            )
    for name in (target_name, mapping_name):
        allowed = (
            name in conversion.get("added_tables", [])
            if name not in before["tables"]
            else conversion.get("tables", {}).get(name, {}).get("added_rows") is True
        )
        if not allowed:
            raise IdentityInventoryError(
                f"NULL reference target/mapping additions are not approved: {label}"
            )
    for key, evidence in contract["changes"].items():
        if not isinstance(evidence, Mapping) or set(evidence) != {
            "before",
            "after",
            "target_row_key",
            "mapping_row_key",
            "mapping_row_sha256",
        }:
            raise IdentityInventoryError(
                f"NULL reference fill needs exact cell and row hashes: {label}"
            )
        old_row = original["rows"].get(key)
        new_row = current["rows"].get(key)
        target_row = target["rows"].get(evidence["target_row_key"])
        mapping_row = mapping["rows"].get(evidence["mapping_row_key"])
        if any(
            row is None or row["count"] != 1
            for row in (old_row, new_row, target_row, mapping_row)
        ):
            raise IdentityInventoryError(
                f"NULL reference fill names a missing/ambiguous persisted row: {label}"
            )
        if evidence["target_row_key"] in before["tables"].get(target_name, {}).get(
            "rows", {}
        ) or evidence["mapping_row_key"] in before["tables"].get(mapping_name, {}).get(
            "rows", {}
        ):
            raise IdentityInventoryError(
                f"NULL reference fill requires newly persisted target/mapping rows: {label}"
            )
        # Rows are proven non-None above; identity values are already safe
        # allowlisted inventory fields, never arbitrary mapping content.
        reference = new_row["identity"].get(column)
        if (
            column not in old_row["identity"]
            or old_row["identity"][column] is not None
            or old_row["columns"].get(column) != content_hash(None)
            or evidence["before"] != content_hash(None)
            or type(reference) is not int
            or reference <= 0
            or evidence["after"] != content_hash(reference)
            or new_row["columns"].get(column) != evidence["after"]
            or target_row["columns"].get(target_column) != evidence["after"]
            or mapping_row["columns"].get(mapping_target) != evidence["after"]
            or mapping_row["columns"].get(mapping_source)
            != old_row["columns"][original["primary_key"][0]]
            or mapping_row["sha256"] != evidence["mapping_row_sha256"]
        ):
            raise IdentityInventoryError(
                f"NULL reference fill does not match original NULL and exact persisted mapping: {label}"
            )
    return contract["changes"]


def verify_identity_inventory(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    *,
    conversion_manifest: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare exhaustive rows; explicit conversions never waive immutable identity."""
    from daylily_tapdb import audit_inventory as audit

    mode = before.get("inventory_mode")
    if mode is not None:
        audit.validate_mode(mode)
    if after.get("inventory_mode") != mode:
        raise IdentityInventoryError("Identity inventory modes differ")
    version = before.get("schema_version")
    if not isinstance(version, str) or version not in _evidence_versions(
        mode is not None
    ):
        raise IdentityInventoryError("Unsupported identity evidence version")
    validate_receipt(before, version)
    validate_receipt(after, version)
    if mode is not None:
        for inventory in (before, after):
            if "limits" not in inventory or "audit_log" not in inventory["tables"]:
                raise IdentityInventoryError(
                    "Compact inventory lacks limits/audit evidence"
                )
            audit_limit = InventoryLimits.parse(
                inventory["limits"]
            ).max_audit_source_bytes
            for name, table in inventory["tables"].items():
                if name == "audit_log":
                    audit.validate_summary(table, max_source_bytes=audit_limit)
                elif "audit_digest" in table:
                    raise IdentityInventoryError(
                        "Only audit_log supports compact evidence"
                    )
    if InventoryLimits.parse(before.get("limits")) != InventoryLimits.parse(
        after.get("limits")
    ):
        raise IdentityInventoryError(
            "Inventory limits differ between compared receipts"
        )
    for inventory in (before, after):
        if "limits" not in inventory:
            continue  # Original v1 receipt contract; no configurable limits metadata.
        policy = InventoryLimits.parse(inventory["limits"])
        rows = 0
        evidence_bytes = 0
        for table in inventory["tables"].values():
            if "audit_digest" in table:
                summary = table["audit_digest"]
                rows += summary["row_count"]
                evidence_bytes += len(canonical_json(summary).encode("utf-8"))
                if summary["largest_source_row_bytes"] > policy.max_row_bytes:
                    raise IdentityInventoryError("Compact audit row limit exceeded")
                continue
            for key, row in table["rows"].items():
                rows += row["count"]
                evidence_bytes += len(canonical_json(row).encode("utf-8")) + len(key)
        usage = inventory.get("usage", {})
        largest = usage.get("largest_source_row_bytes")
        if (
            usage.get("rows") != rows
            or usage.get("evidence_bytes") != evidence_bytes
            or type(largest) is not int
            or largest < 0
            or rows > policy.max_rows
            or evidence_bytes > policy.max_receipt_bytes
            or largest > policy.max_row_bytes
        ):
            raise IdentityInventoryError(
                "Identity receipt usage does not satisfy its recorded inventory_limits"
            )
    conversion = conversion_manifest or {
        "schema_version": CONVERSION_VERSION,
        "tables": {},
        "added_tables": [],
    }
    if conversion.get("schema_version") != CONVERSION_VERSION or set(conversion) - {
        "schema_version",
        "tables",
        "added_tables",
        "target",
    }:
        raise IdentityInventoryError("Unknown identity conversion manifest")
    declared = conversion.get("tables", {})
    if not isinstance(declared, Mapping) or set(declared) - set(before["tables"]):
        raise IdentityInventoryError("Conversion names an unknown original table")
    violations: list[str] = []
    allowed_target = conversion.get("target", before["target"])
    if (
        after["target"] != allowed_target
        or before["schema_name"] != after["schema_name"]
    ):
        violations.append("target_identity_changed")
    if (
        "target" not in conversion
        and before["physical_target"] != after["physical_target"]
    ):
        violations.append("physical_target_changed")
    for name in sorted(
        set(after["tables"])
        - set(before["tables"])
        - set(conversion.get("added_tables", []))
    ):
        violations.append(f"{name}:undeclared_table_added")
    for name, original in before["tables"].items():
        if name not in after["tables"]:
            violations.append(f"{name}:table_missing")
            continue
        current = after["tables"][name]
        contract = declared.get(name, {})
        if mode is not None and name == "audit_log":
            if contract not in ({}, {"audit_contract": audit.TRANSFORMATION}):
                raise IdentityInventoryError("Unsupported compact audit conversion")
            audit.compare(
                original,
                current,
                schema=before["schema_name"],
                transform=bool(contract),
            )
            continue
        if set(contract) - {
            "added_rows",
            "added_columns",
            "changed_columns",
            "schema_changes",
        }:
            raise IdentityInventoryError(f"Unknown conversion fields for {name}")
        changed = contract.get("changed_columns", {})
        if not isinstance(changed, Mapping) or any(
            not isinstance(change, Mapping) for change in changed.values()
        ):
            raise IdentityInventoryError(
                f"Conversion columns require explicit contracts: {name}"
            )
        immutable = set(original["immutable_columns"]) | set(
            current["immutable_columns"]
        )
        reference_changes = {
            column: _null_reference_changes(
                before,
                after,
                conversion,
                table_name=name,
                column=column,
                contract=change,
            )
            for column, change in changed.items()
            if change.get("kind") == "null_reference_from_mapping/v1"
        }
        if (set(changed) & immutable) - set(reference_changes):
            raise IdentityInventoryError(
                f"Immutable identities cannot be converted: {name}"
            )
        old_columns = {column["name"] for column in original["columns"]}
        new_columns = {column["name"] for column in current["columns"]}
        if old_columns - new_columns:
            violations.append(f"{name}:original_columns_missing")
        if new_columns - old_columns - set(contract.get("added_columns", [])):
            violations.append(f"{name}:undeclared_columns_added")
        if original["primary_key"] != current["primary_key"]:
            violations.append(f"{name}:primary_key_changed")
        metadata_fields = (
            "kind",
            "owner",
            "rls_enabled",
            "rls_forced",
            "columns",
            "constraints",
            "indexes",
            "triggers",
            "policies",
            "dependencies",
        )
        if not contract.get("schema_changes", False) and any(
            original[k] != current[k] for k in metadata_fields
        ):
            violations.append(f"{name}:undeclared_schema_change")
        old_rows, new_rows = original["rows"], current["rows"]
        if set(new_rows) - set(old_rows) and not contract.get("added_rows", False):
            violations.append(f"{name}:undeclared_rows_added")
        for key, old_row in old_rows.items():
            new_row = new_rows.get(key)
            if new_row is None or new_row["count"] < old_row["count"]:
                violations.append(f"{name}:{key}:original_row_missing")
                continue
            if new_row["count"] != old_row["count"] and not contract.get(
                "added_rows", False
            ):
                violations.append(f"{name}:{key}:row_multiplicity_changed")
            for column, old_hash in old_row["columns"].items():
                new_hash = new_row["columns"].get(column)
                if old_hash != new_hash and not (
                    (column in reference_changes and key in reference_changes[column])
                    or (
                        column in changed
                        and column not in reference_changes
                        and _column_change_allowed(
                            old_hash, new_hash, key, changed[column]
                        )
                    )
                ):
                    violations.append(f"{name}:{key}:{column}:value_changed")
    return seal_receipt(
        {
            "schema_version": "tapdb-identity-verification/v1",
            "ok": not violations,
            "violations": sorted(violations),
            "before_sha256": before["sha256"],
            "after_sha256": after["sha256"],
        }
    )
