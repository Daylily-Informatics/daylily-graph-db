"""Non-issuing historical copies. A restore cannot promote one to a writer."""

from __future__ import annotations

from typing import Any, Mapping

from meridian_euid import EUIDError, assert_historical_copy

from daylily_tapdb.backup import introspect
from daylily_tapdb.backup.errors import BackupVerificationError
from daylily_tapdb.backup.manifest import BackupManifest
from daylily_tapdb.backup.service import STATUS_FAIL, STATUS_PASS, CheckResult
from daylily_tapdb.issuance import profile_from_config

HISTORICAL_COPY = "historical_copy"


def check_provenance(cfg: Mapping[str, Any], manifest: BackupManifest) -> CheckResult:
    """Compare identities recorded by the source. No prefix is being claimed."""
    source = manifest.target_identity
    verdict = "governance.historical_copy"
    try:
        assert_historical_copy(
            source_site=source.get("domain_code"),
            source_issuer=source.get("owner_repo_name"),
            target_site=cfg["domain_code"],
            target_issuer=cfg["owner_repo_name"],
        )
    except EUIDError as exc:
        return CheckResult(id=verdict, status=STATUS_FAIL, detail=str(exc))
    for key in ("client_id", "database_name", "schema_name"):
        if not source.get(key) or source[key] != cfg[key]:
            return CheckResult(
                id=verdict, status=STATUS_FAIL, detail=f"Historical {key} differs"
            )
    for key in ("domain_code", "owner_repo_name"):
        if manifest.governance.get(key) != source[key]:
            return CheckResult(
                id=verdict, status=STATUS_FAIL, detail=f"Inconsistent source {key}"
            )
    profile = profile_from_config(cfg)
    # 14.x archives predate the profile field. They carried the historical
    # contract only. Never interpret a missing declaration as a v2 profile.
    recorded = manifest.governance.get("issuance_profile")
    if (recorded is not None or profile.version == 2) and recorded != profile.to_dict():
        return CheckResult(
            id=verdict, status=STATUS_FAIL, detail="Historical issuance profile differs"
        )
    return CheckResult(
        id=verdict,
        status=STATUS_PASS,
        detail="Preserve the original identifiers and owner without prefix claims or issuance",
    )


def protect_copy(connection: Any, *, schema: str, database: str) -> None:
    """Install the copy's write barrier before releasing the retained fence.

    The isolated import has no application CONNECT grants. Keep it operator-only.
    Statement triggers run before row defaults and even legacy allocation
    triggers. The session default alone would be reversible by an ordinary user.
    """
    ident = introspect.quote_ident
    namespace = ident(schema)
    routine = f"{namespace}.tapdb_reject_historical_write()"
    tables = introspect.list_tables(connection, schema)
    if not tables:
        raise BackupVerificationError("Cannot protect an empty historical schema")
    connection.exec_driver_sql(
        f"CREATE FUNCTION {routine} RETURNS trigger LANGUAGE plpgsql "
        "SET search_path = pg_catalog AS $$ BEGIN "
        "RAISE EXCEPTION 'TapDB historical copy is read-only' "
        "USING ERRCODE = '25006'; END; $$"
    )
    for table in tables:
        relation = f"{namespace}.{ident(table)}"
        connection.exec_driver_sql(
            "CREATE TRIGGER tapdb_historical_read_only BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE "
            f"ON {relation} FOR EACH STATEMENT EXECUTE FUNCTION {routine}"
        )
        connection.exec_driver_sql(
            f"ALTER TABLE {relation} ENABLE ALWAYS TRIGGER tapdb_historical_read_only"
        )
    for objects in ("TABLES", "SEQUENCES", "ROUTINES"):
        connection.exec_driver_sql(
            f"REVOKE ALL ON ALL {objects} IN SCHEMA {namespace} FROM PUBLIC"
        )
    connection.exec_driver_sql(
        f"ALTER DATABASE {ident(database)} SET default_transaction_read_only = on"
    )
