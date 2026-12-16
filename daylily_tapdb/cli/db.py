"""Database management commands for TAPDB CLI."""

import getpass
import json
import os
import re
import subprocess
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import perf_counter
from typing import Annotated, Any, Mapping, Optional
from urllib.parse import urlencode

import typer
from cli_core_yo import ccyo_out
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from daylily_tapdb import TAPDBConnection
from daylily_tapdb.backup.engine import sanitized_libpq_environment
from daylily_tapdb.cli.census import census
from daylily_tapdb.cli.db_config import get_config_path, get_db_config
from daylily_tapdb.cli.identity import identity_app
from daylily_tapdb.cli.issuance import announce_issuance, issuance_app
from daylily_tapdb.cli.migration19 import migrate, state_app
from daylily_tapdb.cli.migration_run import archive_app
from daylily_tapdb.cli.output import dry_run_requested, emit_document, json_requested
from daylily_tapdb.cli.runtime_principal import runtime_principal_app
from daylily_tapdb.cli.search_index import search_index
from daylily_tapdb.cli.sequences import (
    _observer_scope,
    _validate_observer_options,
    sequences_app,
)
from daylily_tapdb.cli.typed_migrations import typed_migration
from daylily_tapdb.governance import GovernanceContext
from daylily_tapdb.migration_identity import (
    CommittedMigrationMismatchError,
    MigrationPreflightError,
    apply_migration_preflight,
    build_migration_preflight,
    finalize_migration_abort,
    finalize_migration_recovery,
    load_json_receipt,
    write_json_receipt,
)
from daylily_tapdb.runtime_principal import (
    operator_connection,
    operator_session,
    runtime_schema_permission_phases,
)
from daylily_tapdb.schema_inventory import (
    diff_schema_inventory,
    drift_entry_counts,
    find_schema_root,
    load_expected_schema_inventory,
    load_live_schema_inventory,
    schema_asset_files,
    schema_root_candidates,
)
from daylily_tapdb.security_context import (
    assert_operator_role,
    operator_role_assertion_sql,
)
from daylily_tapdb.templates import (
    ConfigIssue as _ConfigIssue,
)
from daylily_tapdb.templates import (
    find_config_dir as _loader_find_config_dir,
)
from daylily_tapdb.templates import (
    find_duplicate_template_keys as _loader_find_duplicate_template_keys,
)
from daylily_tapdb.templates import (
    find_tapdb_core_config_dir as _loader_find_tapdb_core_config_dir,
)
from daylily_tapdb.templates import (
    load_template_configs as _loader_load_template_configs,
)
from daylily_tapdb.templates import (
    resolve_seed_config_dirs as _loader_resolve_seed_config_dirs,
)
from daylily_tapdb.templates import (
    seed_templates as _loader_seed_templates,
)
from daylily_tapdb.templates import (
    validate_template_configs as _loader_validate_template_configs,
)
from daylily_tapdb.timezone_utils import utc_now

console = Console()

_MERIDIAN_PREFIX_RE = re.compile(r"^[0-9A-HJ-NP-TV-Z]{1,4}$")
_RESERVED_PREFIXES = {"GX", "TGX", "WX", "WSX", "XX", "AY"}
_TAPDB_CORE_OWNER = "daylily-tapdb"


def _normalize_instance_prefix(prefix: str) -> str:
    """Normalize/validate an instance_prefix.

    Phase 1 rule: prefixes drive per-prefix sequences;
    missing/invalid prefixes should fail early.
    """
    if prefix is None:
        raise ValueError("instance_prefix cannot be None")
    normalized = str(prefix).strip().upper()
    if not normalized:
        raise ValueError("instance_prefix cannot be empty")
    if not _MERIDIAN_PREFIX_RE.fullmatch(normalized):
        raise ValueError(
            f"instance_prefix must match ^[0-9A-HJ-NP-TV-Z]{{1,4}}$, got: {prefix!r}"
        )
    return normalized


def _normalize_meridian_prefix(prefix: str, field_name: str) -> str:
    """Normalize/validate Meridian-safe EUID prefixes."""
    if prefix is None:
        raise ValueError(f"{field_name} cannot be None")
    normalized = str(prefix).strip().upper()
    if not normalized:
        raise ValueError(f"{field_name} cannot be empty")
    if not _MERIDIAN_PREFIX_RE.match(normalized):
        raise ValueError(
            f"{field_name} must match ^[0-9A-HJ-NP-TV-Z]{{1,4}}$, got: {prefix!r}"
        )
    if normalized in _RESERVED_PREFIXES:
        raise ValueError(
            f"{field_name} cannot reuse reserved TAPDB prefix {normalized!r}"
        )
    return normalized


def _shared_sequence_name(prefix: str) -> str:
    return f"{_normalize_instance_prefix(prefix).lower()}_instance_seq"


def _required_identity_prefixes(env: "Environment") -> dict[str, str]:
    """Return validated TapDB-managed identity prefixes for the namespace."""
    from daylily_tapdb.issuance import profile_from_config

    return profile_from_config(_get_db_config(env)).identity_prefixes()


def _sync_identity_prefix_config(
    cfg: Mapping[str, Any], *, schema_ddl: str = ""
) -> None:
    """Commit schema, fresh baseline, issuer and grants in one operator transaction."""
    from daylily_tapdb.issuance import issuance_profile_binding_sql, profile_from_config
    from daylily_tapdb.runtime_principal import grant_proven_runtime_sequences

    profile = profile_from_config(cfg)
    prefixes = profile.identity_prefixes()
    governance = GovernanceContext.for_config(cfg, profile)
    if profile.version == 1:
        governance.require_profile(profile)
    issuance_sql = issuance_profile_binding_sql(cfg, governance=governance)
    schema_name = str(cfg["schema_name"])
    runtime_user = str(cfg["user"])
    domain_code = str(cfg["domain_code"])
    owner_repo_name = str(cfg["owner_repo_name"]).strip()
    if not owner_repo_name:
        raise ValueError("owner_repo_name is required for identity prefix sync")
    values_sql = ",\n        ".join(
        "("
        f"{_quoted_sql_literal(entity)}, "
        f"{_quoted_sql_literal(domain_code)}, "
        f"{_quoted_sql_literal(owner_repo_name)}, "
        f"{_quoted_sql_literal(prefix)}"
        ")"
        for entity, prefix in prefixes.items()
    )
    sequences_sql = "\n    ".join(
        f'CREATE SEQUENCE IF NOT EXISTS "{_shared_sequence_name(prefix)}";'
        for prefix in sorted(set(prefixes.values()))
    )
    sql = f"""
    DO $tapdb$
    BEGIN
      IF EXISTS (
        SELECT 1
        FROM tapdb_identity_prefix_config AS existing
        JOIN (VALUES {values_sql})
          AS required(entity, domain_code, issuer_app_code, prefix)
          USING (entity, domain_code, issuer_app_code)
        WHERE existing.prefix IS DISTINCT FROM required.prefix
      ) THEN
        RAISE EXCEPTION
          'Existing TapDB identity prefix configuration conflicts with the required registry';
      END IF;
    END
    $tapdb$;

    INSERT INTO tapdb_identity_prefix_config(entity, domain_code, issuer_app_code, prefix)
    VALUES {values_sql}
    ON CONFLICT (entity, domain_code, issuer_app_code) DO NOTHING;

    {sequences_sql}

    """
    defaults, grants = runtime_schema_permission_phases(
        schema_name, runtime_user, operator_user=str(cfg["operator_user"])
    )
    try:
        with operator_connection(cfg, isolation_level="REPEATABLE READ") as connection:
            connection.execute(text(_set_operator_context_sql(schema_name, cfg)))
            # Defaults are applied when each object is created. A later REVOKE
            # of the defaults cannot remove access already inherited by objects.
            connection.execute(text(defaults))
            if schema_ddl:
                connection.exec_driver_sql(
                    schema_ddl, execution_options={"no_parameters": True}
                )
            connection.execute(text(issuance_sql))
            connection.execute(text(sql))
            if profile.role_prefixes is not None:
                from daylily_tapdb.sequences import ensure_instance_prefix_sequence

                for token in sorted(
                    profile.role_prefixes.prefixes() - set(prefixes.values())
                ):
                    ensure_instance_prefix_sequence(connection, token)
            elif profile.external_reference_prefix:
                from daylily_tapdb.sequences import ensure_instance_prefix_sequence

                ensure_instance_prefix_sequence(
                    connection, profile.external_reference_prefix
                )
            # A failed replay must not install a new login or leave table
            # access behind for a conflicting or incomplete native issuer.
            connection.execute(
                text(
                    _runtime_scope_binding_sql(schema_name, cfg)
                    + ";\n"
                    + f"GRANT CONNECT ON DATABASE {_quoted_sql_ident(str(cfg['database']))} "
                    + f"TO {_quoted_sql_ident(runtime_user)};\n"
                    + grants
                )
            )
            grant_proven_runtime_sequences(connection, cfg)
    except DBAPIError as exc:
        primary = getattr(getattr(exc.orig, "diag", None), "message_primary", None)
        conflict = "Existing TapDB identity prefix configuration conflicts with the required registry"
        # Only this exact operator-authored SQL error is safe to render. Other
        # driver messages may contain row values or connection details.
        profile_conflict = (
            "Existing native issuance profile conflicts with explicit configuration"
        )
        public_errors = {
            conflict,
            profile_conflict,
            "Global or PUBLIC default privileges conflict with constrained runtime binding",
            "TapDB 11 requires reviewed integrity-adopt; schema apply cannot adopt existing history",
        }
        message = primary if primary in public_errors else "Database transaction failed"
        action = "provision schema" if schema_ddl else "sync identity prefix config"
        raise RuntimeError(f"Failed to {action}: {message}") from exc


def _ensure_instance_prefix_sequence(env: "Environment", prefix: str) -> None:
    """Delegate create/noop validation to the shared allocator implementation."""
    from daylily_tapdb.runtime_principal import grant_proven_runtime_sequences
    from daylily_tapdb.sequences import ensure_instance_prefix_sequence

    normalized = _normalize_instance_prefix(prefix)
    cfg = _get_db_config(env)
    with operator_connection(cfg, isolation_level="REPEATABLE READ") as connection:
        connection.execute(
            text(_set_operator_context_sql(str(cfg["schema_name"]), cfg))
        )
        ensure_instance_prefix_sequence(connection, normalized)
        grant_proven_runtime_sequences(connection, cfg)


def _migration_baseline_sql(schema_root: Path) -> str:
    """Record only the migrations packaged with the schema being created."""
    migrations = sorted((schema_root / "migrations").glob("*.sql"))
    if not migrations:
        raise FileNotFoundError(
            f"No packaged SQL migrations in {schema_root / 'migrations'}"
        )
    values = ", ".join(f"({_quoted_sql_literal(path.name)})" for path in migrations)
    return f"INSERT INTO _tapdb_migrations (filename) VALUES {values};"


def _find_config_dir() -> Path:
    """Find the TAPDB config directory with template JSON files."""
    return _loader_find_config_dir()


def _find_tapdb_core_config_dir() -> Path:
    """Find TAPDB's built-in core template config directory."""
    return _loader_find_tapdb_core_config_dir()


def _resolve_seed_config_dirs(config_path: Optional[Path]) -> list[Path]:
    """Resolve ordered template config directories for seeding.

    Always includes TAPDB core config first, then caller-provided/auto-discovered
    client config when different.
    """
    return _loader_resolve_seed_config_dirs(config_path)


class Environment(str, Enum):
    target = "target"


def _ensure_dirs():
    """Ensure config directories exist."""
    config_dir = get_config_path().parent
    log_dir = config_dir / "logs"
    config_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)


def _log_operation(env: str, operation: str, details: str = ""):
    """Log database operations for audit trail."""
    _ensure_dirs()
    log_file = (get_config_path().parent / "logs") / "db_operations.log"
    timestamp = utc_now().isoformat()
    user = os.environ.get("USER", "unknown")
    with open(log_file, "a") as f:
        f.write(f"{timestamp} | {user} | {env} | {operation} | {details}\n")


def _get_db_config(env: Environment) -> dict:
    """Get database configuration for the explicit target."""
    _ = env
    return get_db_config()


def _auth_for_connection_role(
    cfg: Mapping[str, Any], connection_role: str
) -> dict[str, Any]:
    """Select explicit runtime or separately authenticated operator credentials."""

    if connection_role == "runtime":
        return {
            "user": cfg["user"],
            "password": cfg.get("password") if "password" in cfg else None,
            "secret_arn": cfg.get("secret_arn") or None,
            "iam_auth": str(cfg.get("iam_auth") or "").strip().lower()
            in {"true", "1", "yes", "on"},
        }
    if connection_role != "operator":
        raise ValueError("connection_role must be 'runtime' or 'operator'")
    if cfg.get("operator_configured") is not True:
        raise RuntimeError(
            "This operation requires explicit target.operator credentials"
        )
    operator_user = str(cfg.get("operator_user") or "").strip()
    runtime_user = str(cfg.get("user") or "").strip()
    if not operator_user or operator_user == runtime_user:
        raise RuntimeError(
            "target.operator.user must be non-empty and distinct from target.user"
        )
    return {
        "user": operator_user,
        "password": cfg.get("operator_password")
        if "operator_password" in cfg
        else None,
        "secret_arn": cfg.get("operator_secret_arn") or None,
        "iam_auth": cfg.get("operator_iam_auth") is True,
    }


def _configured_schema_name(env: Environment) -> Optional[str]:
    cfg = _get_db_config(env)
    raw_schema_name = cfg.get("schema_name")
    if raw_schema_name is None:
        return None
    schema_name = str(raw_schema_name).strip()
    return schema_name or None


def _get_schema_name(env: Environment) -> str:
    """Return the configured PostgreSQL schema name for TAPDB objects."""
    schema_name = _configured_schema_name(env)
    if schema_name is None:
        raise ValueError("schema_name must be configured for TAPDB DB commands")
    return schema_name


def _get_connection_string(env: Environment, database: Optional[str] = None) -> str:
    """Build PostgreSQL connection string for display.

    Intentionally omits any password. Commands use PGPASSWORD/.pgpass for auth.
    For aurora environments, appends ``?sslmode=verify-full``.
    """
    cfg = _get_db_config(env)
    db = database or cfg["database"]
    base = f"postgresql://{cfg['user']}@{cfg['host']}:{cfg['port']}/{db}"
    if cfg.get("engine_type") == "aurora":
        query = {"sslmode": "verify-full"}
        hostaddr = str(cfg.get("hostaddr") or "").strip()
        if hostaddr:
            query["hostaddr"] = hostaddr
        return f"{base}?{urlencode(query)}"
    return base


def _resolved_target_label(cfg: dict[str, str]) -> str:
    return (
        f"{cfg.get('client_id')}/{cfg.get('database_name')}/"
        f"{cfg.get('schema_name')}@{cfg.get('database')}"
    )


def _require_destructive_confirmation(
    cfg: dict[str, str], *, operation: str, confirm_target: Optional[str]
) -> None:
    policy = str(cfg.get("destructive_operations") or "confirm_required").strip()
    target_label = _resolved_target_label(cfg)
    if policy == "blocked":
        raise RuntimeError(
            f"Destructive operation '{operation}' is blocked for target {target_label}."
        )
    if policy == "allowed":
        return
    if confirm_target != target_label:
        ccyo_out.error("\nWARNING: DESTRUCTIVE OPERATION")
        ccyo_out.print_text(f"Operation: [bold]{operation}[/bold]")
        ccyo_out.print_text(f"Target:    [bold]{target_label}[/bold]")
        ccyo_out.print_text(
            f"Rerun with [cyan]--confirm-target {target_label}[/cyan] to proceed."
        )
        raise typer.Exit(1)


def _schema_root_candidates() -> list[Path]:
    """Return ordered candidate roots for TAPDB schema assets."""
    return schema_root_candidates()


def _find_schema_root(required_subpath: Optional[Path] = None) -> Path:
    """Resolve the schema root from known candidate locations."""
    return find_schema_root(required_subpath)


def _find_schema_file() -> Path:
    """Find the TAPDB schema SQL file."""
    try:
        schema_root = _find_schema_root(required_subpath=Path("tapdb_schema.sql"))
        return schema_root / "tapdb_schema.sql"
    except FileNotFoundError:
        pass

    raise FileNotFoundError(
        "Cannot find schema/tapdb_schema.sql. "
        "Run from the daylily-tapdb repo root or ensure schema is installed."
    )


def _run_psql(
    env: Environment,
    sql: str = None,
    file: Path = None,
    database: str = None,
    user: Optional[str] = None,
    connection_role: str = "runtime",
    operator_authority: str = "complete",
) -> tuple[bool, str]:
    """Run psql command and return (success, output).

    For aurora engine_type environments, delegates to
    ``AuroraSchemaDeployer.run_psql`` which enforces SSL
    (``sslmode=verify-full``) and uses IAM auth or Secrets Manager.
    """
    cfg = _get_db_config(env)
    if operator_authority not in {"complete", "create_database", "database_owner"}:
        raise ValueError("Unknown operator authority purpose")
    if operator_authority != "complete" and connection_role != "operator":
        raise ValueError("Lifecycle authority requires the explicit operator")
    auth = _auth_for_connection_role(cfg, connection_role)
    selected_user = user or str(auth["user"])
    db = database or cfg["database"]
    schema_name = (
        _configured_schema_name(env) if _uses_configured_database(database) else None
    )
    apply_search_path = schema_name is not None

    if cfg.get("engine_type") == "aurora":
        from daylily_tapdb.aurora.schema_deployer import AuroraSchemaDeployer

        context_sql = None
        if apply_search_path:
            context_sql = (
                _set_operator_context_sql(
                    schema_name, cfg, authority=operator_authority
                )
                if connection_role == "operator"
                else _set_runtime_context_sql(schema_name, cfg)
            )
        elif connection_role == "operator":
            context_sql = _operator_role_assertion_sql(
                cfg=cfg, authority=operator_authority
            )
        return AuroraSchemaDeployer.run_psql(
            host=cfg["host"],
            port=int(cfg["port"]),
            server_port=int(cfg["server_port"]) if "server_port" in cfg else None,
            user=selected_user,
            database=db,
            region=cfg["region"],
            profile=cfg.get("aws_profile") or None,
            sslrootcert=cfg.get("sslrootcert") or None,
            iam_auth=bool(auth["iam_auth"]),
            secret_arn=auth["secret_arn"],
            password=auth["password"],
            hostaddr=cfg.get("hostaddr") or None,
            sql=sql,
            file=file,
            setup_sql=context_sql,
        )

    cmd = [
        "psql",
        "-X",  # do not read ~/.psqlrc
        "-q",  # quiet
        "-t",  # tuples only
        "-A",  # unaligned
        "-h",
        cfg["host"],
        "-p",
        cfg["port"],
        "-U",
        selected_user,
        "-d",
        db,
        "-v",
        "ON_ERROR_STOP=1",
    ]

    if apply_search_path:
        context_sql = (
            _set_operator_context_sql(schema_name, cfg, authority=operator_authority)
            if connection_role == "operator"
            else _set_runtime_context_sql(schema_name, cfg)
        )
        cmd.extend(["-c", context_sql])
    elif connection_role == "operator":
        cmd.extend(
            ["-c", _operator_role_assertion_sql(cfg=cfg, authority=operator_authority)]
        )

    if file:
        cmd.extend(["-f", str(file)])
    elif sql:
        cmd.extend(["-c", sql])

    env_vars = sanitized_libpq_environment()
    if auth["password"]:
        env_vars["PGPASSWORD"] = str(auth["password"])

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=env_vars,
        )
        if result.returncode == 0:
            return True, (result.stdout or "").strip()
        return False, (result.stdout + result.stderr).strip()
    except FileNotFoundError:
        return False, "psql not found. Please install PostgreSQL client."
    except Exception as e:
        return False, str(e)


def _quoted_sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _quoted_sql_ident(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _set_search_path_sql(schema_name: str) -> str:
    return f"SET search_path TO {_quoted_sql_ident(schema_name)}"


def _set_runtime_context_sql(schema_name: str, cfg: Mapping[str, Any]) -> str:
    domain_code = str(cfg.get("domain_code") or "").strip()
    owner_repo_name = str(cfg.get("owner_repo_name") or "").strip()
    if not domain_code or not owner_repo_name:
        raise ValueError("domain_code and owner_repo_name are required for DB commands")
    actor = f"cli:{getpass.getuser()}"
    return "; ".join(
        [
            _set_search_path_sql(schema_name),
            "SET session.current_config_identity = "
            + _quoted_sql_literal(str(cfg["config_path"])),
            "SET session.current_schema_name = " + _quoted_sql_literal(schema_name),
            "SET session.current_domain_code = " + _quoted_sql_literal(domain_code),
            "SET session.current_owner_repo_name = "
            + _quoted_sql_literal(owner_repo_name),
            "SET session.current_tenant_id = "
            + _quoted_sql_literal(str(cfg.get("tenant_id") or "")),
            "SET session.additional_tenant_ids = "
            + _quoted_sql_literal(
                "{" + ",".join(cfg.get("additional_tenant_ids", ())) + "}"
            ),
            "SET session.current_username = " + _quoted_sql_literal(actor),
            "SET session.allow_global_rows = "
            + _quoted_sql_literal(
                "true" if bool(cfg.get("allow_global_claims")) else "false"
            ),
        ]
    )


def _set_operator_context_sql(
    schema_name: str, cfg: Mapping[str, Any], *, authority: str = "complete"
) -> str:
    """Install operator context and prove the authenticated physical DB role."""

    base = _set_runtime_context_sql(schema_name, cfg)
    base = base.replace(
        "SET session.current_tenant_id = "
        + _quoted_sql_literal(str(cfg.get("tenant_id") or "")),
        "SET session.current_tenant_id = ''",
    )
    allow_setting = "true" if bool(cfg.get("allow_global_claims")) else "false"
    base = base.replace(
        "SET session.allow_global_rows = " + _quoted_sql_literal(allow_setting),
        "SET session.allow_global_rows = 'true'",
    )
    assertion = _operator_role_assertion_sql(
        schema_name=schema_name, cfg=cfg, authority=authority
    )
    return f"{base}; {assertion}"


def _operator_role_assertion_sql(
    *,
    schema_name: str | None = None,
    cfg: Mapping[str, Any] | None = None,
    authority: str = "complete",
) -> str:
    return operator_role_assertion_sql(
        schema_name=schema_name,
        operator_user=str(cfg["operator_user"]) if cfg is not None else None,
        allow_database_owner=authority == "database_owner",
        allow_create_database=authority == "create_database",
    )


def _runtime_scope_binding_sql(schema_name: str, cfg: Mapping[str, Any]) -> str:
    """Create one immutable authenticated-principal scope binding.

    Re-applying an identical binding is safe.  Changing any security-relevant
    field requires an explicit operator migration instead of silently moving a
    login between tenants or targets.
    """

    runtime_user = str(cfg.get("user") or "").strip()
    config_identity = str(cfg["config_path"]).strip()
    domain_code = str(cfg.get("domain_code") or "").strip().upper()
    owner_repo_name = str(cfg.get("owner_repo_name") or "").strip().lower()
    tenant_id = str(cfg.get("tenant_id") or "").strip()
    if (
        not runtime_user
        or not config_identity
        or not domain_code
        or not owner_repo_name
    ):
        raise ValueError("runtime scope binding requires complete target identity")
    tenant_sql = "NULL" if not tenant_id else f"{_quoted_sql_literal(tenant_id)}::uuid"
    from daylily_tapdb.security_context import canonical_additional_tenant_ids

    additional_sql = (
        _quoted_sql_literal(
            "{"
            + ",".join(
                canonical_additional_tenant_ids(cfg.get("additional_tenant_ids", ()))
            )
            + "}"
        )
        + "::uuid[]"
    )
    values = ", ".join(
        [
            _quoted_sql_literal(runtime_user),
            _quoted_sql_literal(config_identity),
            _quoted_sql_literal(schema_name),
            _quoted_sql_literal(domain_code),
            _quoted_sql_literal(owner_repo_name),
            tenant_sql,
            additional_sql,
            "TRUE" if bool(cfg.get("allow_global_claims")) else "FALSE",
        ]
    )
    exact = " AND ".join(
        [
            f"config_identity = {_quoted_sql_literal(config_identity)}",
            f"schema_name = {_quoted_sql_literal(schema_name)}::name",
            f"domain_code = {_quoted_sql_literal(domain_code)}",
            f"issuer_app_code = {_quoted_sql_literal(owner_repo_name)}",
            f"tenant_id IS NOT DISTINCT FROM {tenant_sql}",
            f"additional_tenant_ids = {additional_sql}",
            "allow_global_rows IS "
            + ("TRUE" if bool(cfg.get("allow_global_claims")) else "FALSE"),
        ]
    )
    role_literal = _quoted_sql_literal(runtime_user)
    return (
        "INSERT INTO tapdb_runtime_principal_scope "
        "(role_name, config_identity, schema_name, domain_code, issuer_app_code, "
        f"tenant_id, additional_tenant_ids, allow_global_rows) VALUES ({values}) "
        "ON CONFLICT (role_name) DO NOTHING; "
        "DO $tapdb_scope_binding$ BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM tapdb_runtime_principal_scope "
        f"WHERE role_name = {role_literal}::name AND {exact}) THEN "
        "RAISE EXCEPTION 'TapDB runtime principal scope binding conflicts with "
        "the configured target'; END IF; END $tapdb_scope_binding$"
    )


def _runtime_schema_create_guard_sql(schema_name: str, runtime_user: str) -> str:
    """Remove and verify CREATE only on the configured TapDB schema."""

    schema = str(schema_name).strip()
    role = str(runtime_user).strip()
    if not schema or not role:
        raise ValueError("runtime schema CREATE guard requires schema and role")
    return (
        f"REVOKE CREATE ON SCHEMA {_quoted_sql_ident(schema)} FROM PUBLIC; "
        f"REVOKE CREATE ON SCHEMA {_quoted_sql_ident(schema)} "
        f"FROM {_quoted_sql_ident(role)}; "
        "DO $tapdb_runtime_schema_create_guard$ BEGIN "
        "IF pg_catalog.has_schema_privilege("
        f"{_quoted_sql_literal(role)}, {_quoted_sql_literal(schema)}, 'CREATE') "
        "THEN RAISE EXCEPTION 'TapDB runtime role retains CREATE on the managed "
        "schema'; END IF; END $tapdb_runtime_schema_create_guard$"
    )


def _with_schema_search_path(
    schema_name: str, sql: str, *, cfg: Optional[Mapping[str, Any]] = None
) -> str:
    setup = (
        _set_runtime_context_sql(schema_name, cfg)
        if cfg is not None
        else _set_search_path_sql(schema_name)
    )
    return f"{setup};\n{sql}"


def _read_file_with_schema_search_path(
    schema_name: str,
    file: Path,
    *,
    cfg: Optional[Mapping[str, Any]] = None,
) -> str:
    return _with_schema_search_path(
        schema_name, file.read_text(encoding="utf-8"), cfg=cfg
    )


def _uses_configured_database(database: Optional[str]) -> bool:
    return database is None


def _ensure_local_role(env: Environment, role_name: str) -> None:
    cfg = _get_db_config(env)
    if cfg.get("engine_type") != "local":
        return

    requested_role = str(role_name or "").strip()
    if not requested_role:
        return

    password = str(cfg.get("password") or "")
    password_clause = " PASSWORD " + _quoted_sql_literal(password) if password else ""
    role_literal = _quoted_sql_literal(requested_role)
    create_sql = (
        "DO $tapdb_roles$ DECLARE target_super BOOLEAN; target_bypass BOOLEAN; "
        "target_createdb BOOLEAN; target_createrole BOOLEAN; "
        "target_replication BOOLEAN; BEGIN "
        "IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user "
        "AND (rolsuper OR rolbypassrls)) THEN "
        "RAISE EXCEPTION 'TapDB operator role must be SUPERUSER or BYPASSRLS'; "
        "END IF; "
        f"SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, rolreplication "
        "INTO target_super, target_bypass, target_createdb, target_createrole, "
        "target_replication "
        f"FROM pg_roles WHERE rolname = {role_literal}; "
        "IF NOT FOUND THEN "
        f"CREATE ROLE {_quoted_sql_ident(requested_role)} LOGIN NOSUPERUSER "
        f"NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION{password_clause}; "
        "ELSIF target_super OR target_bypass OR target_createdb "
        "OR target_createrole OR target_replication THEN "
        "RAISE EXCEPTION 'TapDB runtime role has forbidden PostgreSQL privileges'; "
        "END IF; END $tapdb_roles$;"
    )
    create_ok, create_out = _run_psql(
        env,
        sql=create_sql,
        database="postgres",
        connection_role="operator",
    )
    if not create_ok:
        raise RuntimeError(
            f"Failed to establish safe local PostgreSQL runtime role "
            f"{requested_role!r}: {create_out}"
        )


def _check_db_exists(
    env: Environment,
    database: str,
    *,
    connection_role: str = "runtime",
    operator_authority: str = "complete",
) -> bool:
    """Check if database exists."""
    _get_db_config(env)
    success, psql_out = _run_psql(
        env,
        sql=f"SELECT 1 FROM pg_database WHERE datname = {_quoted_sql_literal(database)}",
        database="postgres",
        connection_role=connection_role,
        operator_authority=operator_authority,
    )
    return success and psql_out.strip() == "1"


def _parse_single_int(output: str) -> int:
    """Parse a single integer value from machine-formatted psql output."""
    for ln in (output or "").splitlines():
        s = ln.strip()
        if not s:
            continue
        try:
            return int(s)
        except ValueError:
            continue
    raise ValueError(f"Could not parse int from output: {output!r}")


def _get_table_counts(env: Environment) -> dict:
    """Get row counts for TAPDB tables."""
    _get_schema_name(env)
    tables = [
        "generic_template",
        "generic_instance",
        "generic_instance_lineage",
        "audit_log",
        "tapdb_identity_prefix_config",
    ]
    counts = {}
    for table in tables:
        success, psql_out = _run_psql(env, sql=f"SELECT COUNT(*) FROM {table}")
        if success:
            try:
                counts[table] = _parse_single_int(psql_out)
            except ValueError:
                counts[table] = "?"
        else:
            counts[table] = None
    return counts


def _schema_exists(env: Environment) -> bool:
    """Check if TAPDB schema exists in database."""
    schema_name = _get_schema_name(env)
    success, psql_out = _run_psql(
        env,
        sql=(
            "SELECT COUNT(*) FROM information_schema.tables"
            f" WHERE table_schema = {_quoted_sql_literal(schema_name)}"
            " AND table_name = 'generic_template'"
        ),
    )
    if not success:
        return False
    try:
        return _parse_single_int(psql_out) > 0
    except ValueError:
        return False


def _seed_operator_schema_exists(cfg: Mapping[str, Any]) -> bool:
    """Verify the configured target/schema with the authenticated operator."""
    schema_name = str(cfg["schema_name"])
    with operator_connection(cfg, read_only=True) as connection:
        exists = connection.execute(
            text(
                "SELECT EXISTS ("
                "SELECT 1 FROM pg_catalog.pg_namespace n "
                "JOIN pg_catalog.pg_class c ON c.relnamespace = n.oid "
                "WHERE n.nspname = :schema_name "
                "AND c.relname = 'generic_template' AND c.relkind IN ('r', 'p')"
                ")"
            ),
            {"schema_name": schema_name},
        ).scalar_one()
        if exists:
            assert_operator_role(
                connection,
                schema_name=schema_name,
                operator_user=str(cfg["operator_user"]),
            )
        return bool(exists)


def _ensure_schema_exists(env: Environment) -> None:
    """Create the configured PostgreSQL schema when it is absent."""
    schema_name = _get_schema_name(env)
    success, psql_out = _run_psql(
        env,
        sql=f"CREATE SCHEMA IF NOT EXISTS {_quoted_sql_ident(schema_name)}",
        connection_role="operator",
        operator_authority="database_owner",
    )
    if not success:
        raise RuntimeError(f"Failed to create schema {schema_name!r}: {psql_out}")


def _run_schema_drift_check(
    env: Environment,
    *,
    strict: bool,
) -> tuple[dict[str, Any], bool]:
    """Build drift payload for CLI output."""
    cfg = _get_db_config(env)
    schema_name = _get_schema_name(env)
    schema_root = _find_schema_root(required_subpath=Path("tapdb_schema.sql"))
    asset_paths = schema_asset_files(schema_root)
    identity_prefixes = _required_identity_prefixes(env)
    dynamic_sequence = _shared_sequence_name(identity_prefixes["generic_template"])

    expected = load_expected_schema_inventory(
        asset_paths,
        dynamic_sequence_name=dynamic_sequence,
    )
    with _tapdb_connection_for_env(
        env,
        app_username="tapdb_schema_drift_check",
        connection_role="operator",
    ) as conn:
        with conn.session_scope(commit=False) as session:
            live = load_live_schema_inventory(session, schema_name=schema_name)

    drift_result = diff_schema_inventory(
        expected,
        live,
        env=env.value,
        database=str(cfg["database"]),
        strict=strict,
        expected_asset_paths=[str(path.resolve()) for path in asset_paths],
    )
    has_drift = drift_result.has_drift
    payload = drift_result.to_payload()
    payload["counts"] = {
        "expected": drift_result.expected.counts(),
        "live": drift_result.live.counts(),
        "missing": drift_entry_counts(drift_result.missing),
        "unexpected": drift_entry_counts(drift_result.unexpected),
    }
    return payload, has_drift


# ============================================================================
# CLI Commands
# ============================================================================

db_app = typer.Typer(help="Database lifecycle commands")
schema_app = typer.Typer(help="Schema lifecycle commands")
schema_app.command("typed-migration")(typed_migration)
schema_app.command("search-index")(search_index)
data_app = typer.Typer(help="Data operations")
config_app = typer.Typer(help="Configuration validation commands")

db_app.add_typer(schema_app, name="schema")
db_app.add_typer(data_app, name="data")
db_app.add_typer(config_app, name="config")
db_app.add_typer(identity_app, name="identity")
db_app.add_typer(sequences_app, name="sequences")
db_app.add_typer(runtime_principal_app, name="runtime-principal")
db_app.add_typer(issuance_app, name="issuance-profile")
db_app.command("migrate")(migrate)
db_app.add_typer(state_app, name="migration-state")
db_app.add_typer(archive_app, name="archive")

db_app.command("census")(census)


@db_app.callback()
def _db_callback(ctx: typer.Context) -> None:
    """Require a TapDB namespace for DB commands except config validation."""
    if ctx.resilient_parsing:
        return

    invoked = (ctx.invoked_subcommand or "").strip().lower()
    if invoked == "config":
        return

    from daylily_tapdb.cli import _require_context

    try:
        _require_context()
    except RuntimeError as exc:
        ccyo_out.error(f"{exc}")
        ccyo_out.print_text(
            "  Example: [cyan]tapdb --client-id atlas --database-name app "
            "--config ~/.config/tapdb/atlas/app/tapdb-config.yaml db create[/cyan]"
        )
        raise typer.Exit(1) from exc


@db_app.command("create")
def db_create(
    owner: Optional[str] = typer.Option(
        None,
        "--owner",
        "-o",
        help="Database owner (must be the configured target.operator.user)",
    ),
):
    """Create the TAPDB database for the explicit target."""
    env = Environment.target
    cfg = _get_db_config(env)
    db_name = cfg["database"]
    operator_user = str(_auth_for_connection_role(cfg, "operator")["user"])
    db_owner = str(owner or operator_user).strip()
    if db_owner != operator_user:
        ccyo_out.error("Database owner must be the configured target.operator.user")
        raise SystemExit(1)

    ccyo_out.print_text(
        "\n[bold cyan]━━━ Create TAPDB Database (explicit target) ━━━[/bold cyan]"
    )
    ccyo_out.print_text(f"  Host:     {cfg['host']}:{cfg['port']}")
    ccyo_out.print_text(f"  Database: {db_name}")
    ccyo_out.print_text(f"  Owner:    {db_owner}")

    try:
        _ensure_local_role(env, cfg["user"])
    except RuntimeError as exc:
        ccyo_out.error(f"{exc}")
        raise SystemExit(1) from exc

    ok, out = _run_psql(
        env,
        sql="SELECT 1",
        database="postgres",
        connection_role="operator",
        operator_authority="create_database",
    )
    if not ok:
        ccyo_out.error("Cannot connect to PostgreSQL for this environment")
        ccyo_out.print_text(f"  {out}")
        raise SystemExit(1)

    if _check_db_exists(
        env, db_name, connection_role="operator", operator_authority="create_database"
    ):
        ccyo_out.warning(f"Database '{db_name}' already exists")
        return

    ccyo_out.warning(f"► Creating database '{db_name}'...")
    sql = f"CREATE DATABASE {_quoted_sql_ident(db_name)} OWNER {_quoted_sql_ident(db_owner)}"
    success, psql_out = _run_psql(
        env,
        sql=sql,
        database="postgres",
        connection_role="operator",
        operator_authority="create_database",
    )
    if not success:
        ccyo_out.error("Failed to create database")
        ccyo_out.print_text(f"  {psql_out}")
        raise SystemExit(1)

    hardening_sql = (
        f"REVOKE CREATE ON DATABASE {_quoted_sql_ident(db_name)} FROM PUBLIC; "
        "REVOKE CREATE ON SCHEMA public FROM PUBLIC"
    )
    if cfg["engine_type"] == "local":
        hardening_sql += (
            f"; GRANT CONNECT ON DATABASE {_quoted_sql_ident(db_name)} "
            f"TO {_quoted_sql_ident(str(cfg['user']))}"
        )
    hardened, hardening_out = _run_psql(
        env,
        sql=hardening_sql,
        connection_role="operator",
        operator_authority="database_owner",
    )
    if not hardened:
        ccyo_out.error("Database created but privilege hardening failed")
        ccyo_out.print_text(f"  {hardening_out}")
        raise SystemExit(1)

    ccyo_out.success(f"Database '{db_name}' created")
    next_command = (
        "tapdb db runtime-principal bootstrap"
        if cfg["engine_type"] == "aurora"
        else "tapdb db schema apply"
    )
    ccyo_out.print_text(f"  Next: [cyan]{next_command}[/cyan]")


@db_app.command("delete")
def db_delete(
    confirm_target: Optional[str] = typer.Option(
        None,
        "--confirm-target",
        help="Required target label for destructive delete confirmation",
    ),
):
    """Delete the TAPDB database for the explicit target."""
    env = Environment.target
    cfg = _get_db_config(env)
    db_name = cfg["database"]

    ok, out = _run_psql(
        env, sql="SELECT 1", database="postgres", connection_role="operator"
    )
    if not ok:
        ccyo_out.error("Cannot connect to PostgreSQL for this environment")
        ccyo_out.print_text(f"  {out}")
        raise typer.Exit(1)

    if not _check_db_exists(env, db_name, connection_role="operator"):
        ccyo_out.warning(f"Database '{db_name}' does not exist")
        return

    _require_destructive_confirmation(
        cfg,
        operation="delete database",
        confirm_target=confirm_target,
    )

    ccyo_out.warning(f"► Deleting database '{db_name}'...")
    term_sql = f"""
    SELECT pg_terminate_backend(pid)
    FROM pg_stat_activity
    WHERE datname = '{db_name}' AND pid <> pg_backend_pid()
    """
    _run_psql(env, sql=term_sql, database="postgres", connection_role="operator")

    success, psql_out = _run_psql(
        env,
        sql=f'DROP DATABASE "{db_name}"',
        database="postgres",
        connection_role="operator",
    )
    if not success:
        ccyo_out.error("Failed to delete database")
        ccyo_out.print_text(f"  {psql_out}")
        raise typer.Exit(1)

    ccyo_out.success(f"Database '{db_name}' deleted")


def _apply_operator_bundle(env: Environment, bundle: str) -> tuple[bool, str]:
    # psql reads the transaction from a private file. Linux bounds each argv
    # entry independently of the total size permitted for the command line.
    with NamedTemporaryFile(mode="w", suffix=".sql", encoding="utf-8") as script:
        script.write(bundle)
        script.flush()
        return _run_psql(env, file=Path(script.name), connection_role="operator")


@schema_app.command("install-object-reference-access")
def install_object_reference_access() -> None:
    """Install the optional object-reference policy on a provisioned TapDB schema."""
    from daylily_tapdb.audit_storage import audit_writer_role
    from daylily_tapdb.runtime_catalog_contract import security_assets

    env = Environment.target
    cfg = _get_db_config(env)
    schema = str(cfg["schema_name"])
    runtime = _quoted_sql_ident(str(cfg["user"]))
    audit_writer = audit_writer_role(str(cfg["database"]), schema)
    function = f"{_quoted_sql_ident(schema)}.tapdb_can_register_object_reference(jsonb)"
    asset = security_assets()["object_reference_access.sql"]
    # The owner-authenticated connection establishes its exact search path.
    # Install the packaged capability and its audit-writer permission atomically.
    bundle = "\n".join(
        [
            "BEGIN;",
            asset,
            f"REVOKE ALL ON TABLE {_quoted_sql_ident(schema)}.tapdb_object_reference_access FROM {runtime};",
            f"GRANT EXECUTE ON FUNCTION {function} TO {_quoted_sql_ident(audit_writer)}, {runtime};",
            "COMMIT;",
        ]
    )
    ok, output = _apply_operator_bundle(env, bundle)
    if not ok:
        ccyo_out.error(f"Object-reference policy installation failed:\n{output}")
        raise SystemExit(1)
    ccyo_out.success(
        "Installed the object-reference policy; enrollment is a separate runtime-principal operation"
    )


@schema_app.command("apply")
def db_schema_apply(
    reinitialize: bool = typer.Option(
        False,
        "--reinitialize",
        "-r",
        help="Re-apply idempotent schema operations and refresh existing objects.",
    ),
    claim_template_prefix: Annotated[
        bool,
        typer.Option(
            "--claim-template-prefix",
            help="Register the configured template prefix to this explicit owner",
        ),
    ] = False,
):
    """Apply TAPDB schema to an existing database.

    Failures use SystemExit, as in the native backup CLI: cli_core_yo runs
    Click with standalone_mode=False and discards a returned typer.Exit code.
    """
    env = Environment.target
    _ensure_dirs()
    cfg = _get_db_config(env)

    ccyo_out.print_text(
        "\n[bold cyan]━━━ Apply TAPDB Schema (explicit target) ━━━[/bold cyan]"
    )
    ccyo_out.print_text(f"  Host:     {cfg['host']}:{cfg['port']}")
    ccyo_out.print_text(f"  Database: {cfg['database']}")
    ccyo_out.print_text(f"  Schema:   {_get_schema_name(env)}")
    ccyo_out.print_text(f"  User:     {cfg['user']}")
    ccyo_out.print_text("")

    # Schema application is an operator operation. Authenticate against the
    # configured database, not the control database using the runtime login.
    # A connection/authority failure must not be reported as database absence.
    try:
        schema_preexisted = _seed_operator_schema_exists(cfg)
    except Exception as exc:
        ccyo_out.error(
            "Operator schema-apply preflight could not verify the configured "
            f"database and schema ({type(exc).__name__})"
        )
        raise SystemExit(1) from exc

    if claim_template_prefix:
        from daylily_tapdb.issuance import claim_configured_template_prefix

        claim_configured_template_prefix(cfg)

    try:
        schema_file = _find_schema_file()
        ccyo_out.success(f"Schema file: {schema_file}")
    except FileNotFoundError as e:
        ccyo_out.error(f"{e}")
        raise SystemExit(1)

    try:
        _ensure_schema_exists(env)
    except RuntimeError as e:
        ccyo_out.error(f"{e}")
        raise SystemExit(1)

    if schema_preexisted:
        if reinitialize:
            ccyo_out.warning("► Reapplying schema to refresh existing TAPDB objects...")
        else:
            ccyo_out.warning(
                "► Schema already exists; reapplying idempotent schema to "
                "refresh functions, triggers, and tables..."
            )
    else:
        ccyo_out.warning("► Applying schema...")
    rls_file = schema_file.parent / "rls.sql"
    if not rls_file.is_file():
        ccyo_out.error(f"Required RLS schema asset not found: {rls_file}")
        raise SystemExit(1)
    identity_file = schema_file.parent / "runtime_identity_authorization.sql"
    if not identity_file.is_file():
        ccyo_out.error(
            f"Required identity authorization asset not found: {identity_file}"
        )
        raise SystemExit(1)
    reference_access_file = schema_file.parent / "object_reference_access.sql"
    if not reference_access_file.is_file():
        ccyo_out.error(
            f"Required object-reference authorization asset not found: {reference_access_file}"
        )
        raise SystemExit(1)
    schema_name = _get_schema_name(env)
    runtime_user = str(cfg["user"])
    operator_user = str(_auth_for_connection_role(cfg, "operator")["user"])
    from daylily_tapdb.audit_storage import audit_writer_install_sql

    try:
        baseline = (
            "" if schema_preexisted else _migration_baseline_sql(schema_file.parent)
        )
    except FileNotFoundError as exc:
        ccyo_out.error(str(exc))
        raise SystemExit(1) from exc
    schema_bundle = (
        "SELECT set_config('session.current_username', 'migration:schema-apply', true);\n"
        "DO $v11_adoption_guard$ BEGIN IF to_regclass('generic_instance') IS NOT NULL "
        "AND to_regclass('tapdb_history_epoch') IS NULL THEN RAISE EXCEPTION "
        "'TapDB 11 requires reviewed integrity-adopt; schema apply cannot adopt existing history'; "
        "END IF; END $v11_adoption_guard$;\n"
        + schema_file.read_text(encoding="utf-8")
        + "\n"
        + rls_file.read_text(encoding="utf-8")
        + "\n"
        + identity_file.read_text(encoding="utf-8")
        + "\n"
        + reference_access_file.read_text(encoding="utf-8")
        + "\n"
        + audit_writer_install_sql(str(cfg["database"]), schema_name, operator_user)
        + "\n"
        + _runtime_schema_create_guard_sql(schema_name, runtime_user)
        + ";\n"
        + baseline
    )
    try:
        _sync_identity_prefix_config(cfg, schema_ddl=schema_bundle)
    except (ValueError, RuntimeError) as exc:
        _log_operation(
            env.value, "SCHEMA_APPLY_FAILED", "Schema or runtime binding failed"
        )
        ccyo_out.error(f"Schema apply failed: {exc}")
        raise SystemExit(1) from exc

    _log_operation(env.value, "SCHEMA_APPLY", f"Schema applied from {schema_file}")
    ccyo_out.success("Schema, identity prefixes and runtime grants applied")
    ccyo_out.heading("Tables available:")
    for table in [
        "generic_template",
        "generic_instance",
        "generic_instance_lineage",
        "audit_log",
        "tapdb_identity_prefix_config",
    ]:
        ccyo_out.success(f"  {table}")


@schema_app.command("status")
def db_status():
    """Check TAPDB schema status for the explicit target."""
    env = Environment.target
    cfg = _get_db_config(env)

    ccyo_out.print_text(
        "\n[bold cyan]━━━ TAPDB Status (explicit target) ━━━[/bold cyan]"
    )

    # Check database exists
    if not _check_db_exists(env, cfg["database"]):
        ccyo_out.error(f"Database '{cfg['database']}' does not exist")
        ccyo_out.print_text("\n  Create with: [cyan]tapdb db create[/cyan]")
        raise typer.Exit(1)

    ccyo_out.success(f"Database: {cfg['database']}")
    ccyo_out.success(f"Schema: {_get_schema_name(env)}")

    # Check schema
    if not _schema_exists(env):
        ccyo_out.error("TAPDB schema not found")
        ccyo_out.print_text("\n  Initialize with: [cyan]tapdb db schema apply[/cyan]")
        raise typer.Exit(1)

    ccyo_out.success("Schema objects: installed")

    # Get table counts
    counts = _get_table_counts(env)

    table = Table(title="Table Statistics")
    table.add_column("Table", style="cyan")
    table.add_column("Rows", justify="right")

    for tbl, count in counts.items():
        if count is None:
            table.add_row(tbl, "[red]error[/red]")
        else:
            table.add_row(tbl, str(count))

    ccyo_out.print_text("")
    ccyo_out.print_text(table)

    # Connection info
    ccyo_out.print_text("\n[bold]Connection:[/bold]")
    ccyo_out.print_text(f"  Host: {cfg['host']}:{cfg['port']}")
    ccyo_out.print_text(f"  User: {cfg['user']}")
    if cfg.get("engine_type") == "aurora":
        ccyo_out.warning("  Engine: Aurora PostgreSQL")
        ccyo_out.print_text(f"  Region: {cfg.get('region', 'us-west-2')}")
        ccyo_out.print_text("  SSL:    verify-full (enforced)")
        iam = cfg.get("iam_auth", "true").lower() in ("true", "1", "yes")
        ccyo_out.print_text(f"  Auth:   {'IAM' if iam else 'password'}")
    ccyo_out.print_text(f"  URL:  [dim]{_get_connection_string(env)}[/dim]")


@schema_app.command("drift-check")
def db_schema_drift_check(
    json_output: bool = typer.Option(
        False, "--json", help="Emit machine-readable JSON report"
    ),
    strict: bool = typer.Option(
        False,
        "--strict/--no-strict",
        help=(
            "If strict, fail on unexpected TapDB-owned objects in the TapDB "
            "schema in addition to missing expected objects."
        ),
    ),
):
    """Detect TAPDB schema drift against canonical TAPDB schema assets."""

    json_output = bool(json_output or json_requested())
    env = Environment.target
    cfg = _get_db_config(env)

    def emit_failure(message: str) -> None:
        if json_output:
            emit_document(
                {
                    "status": "error",
                    "target": "explicit",
                    "database": cfg["database"],
                    "schema_name": cfg["schema_name"],
                    "strict": strict,
                    "error": message,
                }
            )
        else:
            ccyo_out.error(message)

    if not _check_db_exists(env, cfg["database"]):
        emit_failure(f"Database '{cfg['database']}' does not exist")
        raise SystemExit(2)

    try:
        payload, has_drift = _run_schema_drift_check(env, strict=strict)
    except Exception as exc:
        emit_failure(str(exc))
        raise SystemExit(2) from exc

    if json_output:
        emit_document(payload)
        raise SystemExit(1 if has_drift else 0)

    schema_name = payload.get("schema_name") or "(not found)"
    ccyo_out.print_text(
        "\n[bold cyan]━━━ TAPDB Schema Drift Check (explicit target) ━━━[/bold cyan]"
    )
    ccyo_out.print_text(f"  Database: {payload['database']}")
    ccyo_out.print_text(f"  Schema:   {schema_name}")
    ccyo_out.print_text(f"  Strict:   {'yes' if payload['strict'] else 'no'}")
    counts = payload["counts"]
    ccyo_out.print_text(
        f"  Counts:   expected={counts['expected']} live={counts['live']}"
    )

    if has_drift:
        ccyo_out.error("\nDrift detected")
        for section_name in ("missing", "unexpected"):
            entries = payload[section_name]
            if not any(entries.values()):
                continue
            ccyo_out.print_text(f"\n[bold]{section_name.title()}[/bold]")
            for category, values in entries.items():
                if not values:
                    continue
                ccyo_out.print_text(f"  {category} ({len(values)}):")
                for value in values:
                    ccyo_out.print_text(f"    - {value}")
        raise SystemExit(1)

    ccyo_out.success("\nNo TAPDB schema drift detected")


@schema_app.command("reset")
def db_nuke(
    confirm_target: Optional[str] = typer.Option(
        None,
        "--confirm-target",
        help="Required target label for destructive reset confirmation",
    ),
):
    """
    Completely drop all TAPDB tables and data.

    ⚠️  DESTRUCTIVE OPERATION - This cannot be undone!
    """
    env = Environment.target
    cfg = _get_db_config(env)
    is_aurora = cfg.get("engine_type") == "aurora"

    # Get what will be deleted
    if not _check_db_exists(env, cfg["database"]):
        db_name = cfg["database"]
        ccyo_out.warning(f"Database '{db_name}' does not exist. Nothing to nuke.")
        return

    counts = _get_table_counts(env)
    total_rows = sum(c for c in counts.values() if isinstance(c, int))

    aurora_warning = ""
    if is_aurora:
        aurora_warning = (
            "\n[bold yellow]⚠ AURORA CLUSTER:[/bold yellow] This drops schema "
            "objects only.\n  To delete the Aurora cluster itself, use: "
            "[cyan]tapdb aurora delete[/cyan]\n"
        )

    # Show what will be deleted
    ccyo_out.print_text(
        Panel(
            f"[bold red]⚠️  DESTRUCTIVE OPERATION[/bold red]\n\n"
            f"Target:      [bold]{_resolved_target_label(cfg)}[/bold]\n"
            f"Database:    [bold]{cfg['database']}[/bold]\n"
            f"Schema:      [bold]{_get_schema_name(env)}[/bold]\n"
            f"Host:        {cfg['host']}:{cfg['port']}\n"
            f"{aurora_warning}\n"
            f"[yellow]Data to be deleted:[/yellow]\n"
            f"  • generic_template:         "
            f"{counts.get('generic_template', '?')} rows\n"
            f"  • generic_instance:         "
            f"{counts.get('generic_instance', '?')} rows\n"
            f"  • generic_instance_lineage: "
            f"{counts.get('generic_instance_lineage', '?')}"
            f" rows\n"
            f"  • audit_log:                {counts.get('audit_log', '?')} rows\n"
            f"  • tapdb_identity_prefix_config: "
            f"{counts.get('tapdb_identity_prefix_config', '?')} rows\n"
            f"  • All sequences, triggers, and functions\n\n"
            f"[bold]Total: {total_rows} rows[/bold]",
            title="[red]DATABASE NUKE[/red]",
            border_style="red",
        )
    )

    _require_destructive_confirmation(
        cfg,
        operation="reset schema",
        confirm_target=confirm_target,
    )

    ccyo_out.warning("\n► Nuking TAPDB schema...")

    # Drop order matters for foreign keys
    drop_sql = """  -- noqa: E501
    -- Drop triggers first
    DROP TRIGGER IF EXISTS trigger_set_generic_instance_euid
      ON generic_instance;
    DROP TRIGGER IF EXISTS soft_delete_generic_template
      ON generic_template;
    DROP TRIGGER IF EXISTS soft_delete_generic_instance
      ON generic_instance;
    DROP TRIGGER IF EXISTS soft_delete_generic_instance_lineage
      ON generic_instance_lineage;
    DROP TRIGGER IF EXISTS audit_insert_generic_template
      ON generic_template;
    DROP TRIGGER IF EXISTS audit_insert_generic_instance
      ON generic_instance;
    DROP TRIGGER IF EXISTS audit_insert_generic_instance_lineage
      ON generic_instance_lineage;
    DROP TRIGGER IF EXISTS audit_update_generic_template
      ON generic_template;
    DROP TRIGGER IF EXISTS audit_update_generic_instance
      ON generic_instance;
    DROP TRIGGER IF EXISTS audit_update_generic_instance_lineage
      ON generic_instance_lineage;
    DROP TRIGGER IF EXISTS update_modified_dt_generic_template
      ON generic_template;
    DROP TRIGGER IF EXISTS update_modified_dt_generic_instance
      ON generic_instance;
    DROP TRIGGER IF EXISTS update_modified_dt_generic_instance_lineage
      ON generic_instance_lineage;

    -- Drop tables (order matters for FK constraints)
    DROP TABLE IF EXISTS outbox_event_attempt CASCADE;
    DROP TABLE IF EXISTS outbox_event CASCADE;
    DROP TABLE IF EXISTS inbox_message CASCADE;
    DROP TABLE IF EXISTS audit_log CASCADE;
    DROP TABLE IF EXISTS generic_instance_lineage CASCADE;
    DROP TABLE IF EXISTS generic_instance CASCADE;
    DROP TABLE IF EXISTS generic_template CASCADE;
    DROP TABLE IF EXISTS tapdb_identity_prefix_config CASCADE;
    DROP TABLE IF EXISTS _tapdb_migrations CASCADE;

    -- Drop dynamic/shared sequences
    DO $$
    DECLARE
        seq_record RECORD;
    BEGIN
        FOR seq_record IN
            SELECT sequencename
            FROM pg_sequences
            WHERE schemaname = current_schema()
              AND (
                  sequencename LIKE '%_instance_seq'
                  OR sequencename LIKE '%_audit_seq'
              )
        LOOP
            EXECUTE format('DROP SEQUENCE IF EXISTS %I CASCADE', seq_record.sequencename);
        END LOOP;
    END $$;

    -- Drop functions
    DROP FUNCTION IF EXISTS set_generic_template_euid();
    DROP FUNCTION IF EXISTS set_generic_instance_euid();
    DROP FUNCTION IF EXISTS set_generic_instance_lineage_euid();
    DROP FUNCTION IF EXISTS set_audit_log_euid();
    DROP FUNCTION IF EXISTS tapdb_immutable_issuance();
    DROP FUNCTION IF EXISTS tapdb_policy_identity_prefix(TEXT, JSONB);
    DROP FUNCTION IF EXISTS tapdb_profile_prefix(TEXT, JSONB);
    DROP FUNCTION IF EXISTS tapdb_issuance_policy();
    DROP FUNCTION IF EXISTS meridian_generate_base23(TEXT, TEXT, BIGINT);
    DROP FUNCTION IF EXISTS meridian_decode_base23(TEXT);
    DROP FUNCTION IF EXISTS tapdb_get_identity_prefix(TEXT);
    DROP FUNCTION IF EXISTS tapdb_role_instance_prefix(TEXT, TEXT, TEXT, JSONB, JSONB);
    DROP FUNCTION IF EXISTS tapdb_validate_meridian_prefix(TEXT);
    DROP FUNCTION IF EXISTS tapdb_validate_domain_code(TEXT);
    DROP FUNCTION IF EXISTS tapdb_validate_owner_repo_name(TEXT);
    DROP FUNCTION IF EXISTS tapdb_current_domain_code();
    DROP FUNCTION IF EXISTS tapdb_current_owner_repo_name();
    DROP FUNCTION IF EXISTS tapdb_validate_sandbox_prefix(TEXT);
    DROP FUNCTION IF EXISTS tapdb_current_sandbox_prefix();
    DROP FUNCTION IF EXISTS meridian_generate_euid(TEXT, BIGINT, TEXT);
    DROP FUNCTION IF EXISTS meridian_generate_euid(TEXT, BIGINT);
    DROP FUNCTION IF EXISTS meridian_euid_domain_code(TEXT);
    DROP FUNCTION IF EXISTS meridian_euid_sandbox_prefix(TEXT);
    DROP FUNCTION IF EXISTS meridian_euid_prefix(TEXT);
    DROP FUNCTION IF EXISTS meridian_euid_seq_from_euid(TEXT);
    DROP FUNCTION IF EXISTS meridian_euid_matches(TEXT, TEXT, BIGINT, TEXT);
    DROP FUNCTION IF EXISTS meridian_euid_parts(TEXT);
    DROP FUNCTION IF EXISTS crockford_base32_decode(TEXT);
    DROP FUNCTION IF EXISTS soft_delete_row();
    DROP FUNCTION IF EXISTS record_update();
    DROP FUNCTION IF EXISTS record_insert();
    DROP FUNCTION IF EXISTS update_modified_dt();
    """

    success, psql_out = _run_psql(env, sql=drop_sql)

    if success:
        _log_operation(env.value, "NUKE", f"Deleted {total_rows} rows from all tables")
        ccyo_out.success("TAPDB schema nuked successfully")
        ccyo_out.print_text("\n  Recreate with: [cyan]tapdb db schema apply[/cyan]")
    else:
        ccyo_out.error(f"Nuke failed:\n{psql_out}")
        _log_operation(env.value, "NUKE_FAILED", psql_out[:200])
        raise typer.Exit(1)


def _load_evidence_object(path: Path) -> dict[str, Any]:
    """Read an explicit input; its owning API validates format, hash and target."""
    if not path.is_absolute():
        raise ValueError("Evidence paths must be absolute")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Evidence must be a JSON object")
    return payload


@schema_app.command("migrate")
def db_migrate(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Capture preflight evidence without changes"
    ),
    apply: bool = typer.Option(
        False, "--apply", help="Apply exactly a previously captured preflight"
    ),
    receipt: Optional[Path] = typer.Option(
        None, "--receipt", help="Absolute, new JSON receipt output path"
    ),
    preflight_receipt: Optional[Path] = typer.Option(
        None,
        "--preflight-receipt",
        help="Absolute dry-run receipt required by --apply",
    ),
    source_contract: Annotated[
        Optional[Path],
        typer.Option(
            "--source-contract", help="Absolute historical source-contract receipt"
        ),
    ] = None,
    sequence_mappings: Annotated[
        Optional[Path],
        typer.Option(
            "--sequence-mappings", help="Absolute verified allocator mapping evidence"
        ),
    ] = None,
    writer_fence: Annotated[
        Optional[Path],
        typer.Option(
            "--writer-fence",
            help="Absolute writer-fence declaration, verified against PostgreSQL",
        ),
    ] = None,
    receipts_dir: Annotated[
        Optional[Path],
        typer.Option(
            "--receipts-dir",
            help="Absolute durable recovery receipt directory outside the database",
        ),
    ] = None,
    establish_writer_fence: Annotated[
        bool,
        typer.Option(
            "--establish-writer-fence",
            help="Explicitly close database connections on the retained operator session; reopen only after verified success",
        ),
    ] = False,
    control_config: Annotated[
        Optional[Path],
        typer.Option(
            "--control-config",
            help="Absolute explicit operator config for a different control database on the same server",
        ),
    ] = None,
    provider_contract: Annotated[
        Optional[Path],
        typer.Option(
            "--provider-contract",
            help="Absolute pinned Aurora or community PostgreSQL provider identity JSON",
        ),
    ] = None,
    quarantine_receipt: Annotated[
        Optional[Path],
        typer.Option(
            "--quarantine-receipt",
            help="Absolute reviewed fresh-process takeover receipt",
        ),
    ] = None,
    recovery_family: Annotated[
        Optional[Path],
        typer.Option(
            "--recovery-family",
            help="Absolute sealed recovery-family descriptor bound to the preflight",
        ),
    ] = None,
    observer_config: Annotated[
        Optional[Path],
        typer.Option(
            "--observer-config",
            help="Absolute administrator config for statistics on the control database only",
        ),
    ] = None,
    inventory_workers: Annotated[
        Optional[int],
        typer.Option(
            "--inventory-workers",
            min=1,
            help="CPU workers for row evidence. 1 runs inline.",
        ),
    ] = None,
    inventory_rows_per_fetch: Annotated[
        Optional[int],
        typer.Option(
            "--inventory-rows-per-fetch",
            min=1,
            help="Ordinary rows per cursor fetch (default 256).",
        ),
    ] = None,
    inventory_audit_rows_per_fetch: Annotated[
        Optional[int],
        typer.Option(
            "--inventory-audit-rows-per-fetch",
            min=1,
            help="Ordered audit digest rows per fetch (default 64).",
        ),
    ] = None,
    debug_timing: Annotated[
        bool,
        typer.Option("--debug-timing", help="Write value-free timing events to stderr"),
    ] = False,
):
    """Preflight or transactionally apply identity-preserving migrations."""
    from daylily_tapdb.inventory_execution import (
        DEFAULT_AUDIT_ROWS_PER_FETCH,
        DEFAULT_ROWS_PER_FETCH,
        current_execution,
        inventory_execution,
    )
    from daylily_tapdb.timing import cli_timing, phase

    started = previous = perf_counter()

    def progress(message: str) -> None:
        nonlocal previous
        now = perf_counter()
        typer.echo(
            f"Migration: {message} [elapsed_s={now - started:.3f} previous_s={now - previous:.3f}]",
            err=True,
        )
        previous = now

    env = Environment.target
    cfg = _get_db_config(env)

    ccyo_out.print_text(
        "\n[bold cyan]━━━ Migrate TAPDB Schema (explicit target) ━━━[/bold cyan]"
    )

    if dry_run and apply:
        ccyo_out.error("Choose exactly one of --dry-run or --apply")
        raise SystemExit(2)

    effective_apply = bool(apply) and not dry_run_requested()
    if receipt is None or not receipt.is_absolute():
        ccyo_out.error("--receipt must be an absolute, new JSON file path")
        raise SystemExit(2)
    if receipt.exists():
        ccyo_out.error(f"Receipt path already exists: {receipt}")
        raise SystemExit(2)
    if effective_apply and (
        preflight_receipt is None or not preflight_receipt.is_absolute()
    ):
        ccyo_out.error("--apply requires an absolute --preflight-receipt path")
        raise SystemExit(2)
    if not effective_apply and preflight_receipt is not None:
        ccyo_out.error("--preflight-receipt is valid only with --apply")
        raise SystemExit(2)
    for evidence_path in (
        source_contract,
        sequence_mappings,
        writer_fence,
        receipts_dir,
        control_config,
        provider_contract,
        quarantine_receipt,
        recovery_family,
    ):
        if evidence_path is not None and not evidence_path.is_absolute():
            ccyo_out.error(
                "Migration evidence and recovery directory paths must be absolute"
            )
            raise SystemExit(2)
    if writer_fence is not None and establish_writer_fence:
        ccyo_out.error("Choose --writer-fence or --establish-writer-fence, not both")
        raise SystemExit(2)
    if observer_config is not None and (not establish_writer_fence or not apply):
        ccyo_out.error(
            "--observer-config requires --apply and --establish-writer-fence"
        )
        raise SystemExit(2)
    try:
        _validate_observer_options(observer_config, control_config, provider_contract)
    except (OSError, ValueError) as exc:
        ccyo_out.error(str(exc))
        raise SystemExit(2) from exc
    if effective_apply and establish_writer_fence and control_config is None:
        ccyo_out.error("--establish-writer-fence requires --control-config")
        raise SystemExit(2)
    if control_config is not None and not establish_writer_fence:
        ccyo_out.error("--control-config requires --establish-writer-fence")
        raise SystemExit(2)
    if quarantine_receipt is not None and not establish_writer_fence:
        ccyo_out.error("--quarantine-receipt requires --establish-writer-fence")
        raise SystemExit(2)
    if effective_apply and (
        (writer_fence is None and not establish_writer_fence) or receipts_dir is None
    ):
        ccyo_out.error("--apply requires an explicit writer fence and --receipts-dir")
        raise SystemExit(2)

    announce_issuance(cfg)
    # Find migration files
    default_migrations_dir = _schema_root_candidates()[0] / "migrations"
    try:
        schema_root = _find_schema_root(required_subpath=Path("migrations"))
    except FileNotFoundError:
        ccyo_out.error(f"No migrations directory found at {default_migrations_dir}")
        raise SystemExit(1)
    migrations_dir = schema_root / "migrations"

    target = {
        "engine_type": cfg["engine_type"],
        "host": cfg["host"],
        "port": cfg["port"],
        "database": cfg["database"],
        "schema_name": cfg["schema_name"],
        "config_identity": cfg["config_path"],
        "domain_code": cfg["domain_code"],
        "owner_repo_name": cfg["owner_repo_name"],
        **({"server_port": cfg["server_port"]} if "server_port" in cfg else {}),
        **(
            {"inventory_mode": cfg["inventory_mode"]} if "inventory_mode" in cfg else {}
        ),
        **(
            {"inventory_limits": cfg["inventory_limits"]}
            if "inventory_limits" in cfg
            else {}
        ),
    }
    try:
        if sequence_mappings is not None:
            target["sequence_mappings"] = _load_evidence_object(sequence_mappings)
        active = current_execution()
        # Preserve an embedding caller's pool when no CLI override was supplied.
        options = (
            inventory_workers,
            inventory_rows_per_fetch,
            inventory_audit_rows_per_fetch,
        )
        workers = (
            inventory_workers
            if inventory_workers is not None
            else (active.workers if active else 1)
        )
        rows = (
            inventory_rows_per_fetch
            if inventory_rows_per_fetch is not None
            else (active.rows_per_fetch if active else DEFAULT_ROWS_PER_FETCH)
        )
        audit_rows = (
            inventory_audit_rows_per_fetch
            if inventory_audit_rows_per_fetch is not None
            else (
                active.audit_rows_per_fetch if active else DEFAULT_AUDIT_ROWS_PER_FETCH
            )
        )
        execution = (
            nullcontext()
            if all(option is None for option in options)
            else inventory_execution(
                workers=workers, rows_per_fetch=rows, audit_rows_per_fetch=audit_rows
            )
        )
        progress(
            f"Inventory workers={workers} rows_per_fetch={rows} audit_rows_per_fetch={audit_rows}"
        )
        historical = _load_evidence_object(source_contract) if source_contract else None
        family = _load_evidence_object(recovery_family) if recovery_family else None
        if not effective_apply:
            with cli_timing(debug_timing):
                with (
                    execution,
                    operator_connection(
                        cfg, isolation_level="REPEATABLE READ", read_only=True
                    ) as connection,
                    phase("migration.preflight"),
                ):
                    payload = build_migration_preflight(
                        connection,
                        migrations_dir=migrations_dir,
                        target=target,
                        source_contract=historical,
                        receipts_dir=receipts_dir,
                        recovery_family=family,
                        progress=progress,
                    )
                progress("Writing preflight receipt")
                write_json_receipt(receipt, payload)
            progress("Preflight receipt written")
            ccyo_out.success(
                f"Preflight captured: {len(payload['pending_migrations'])} pending"
            )
            ccyo_out.print_text(f"  Receipt: {receipt}")
            return

        if preflight_receipt is None or receipts_dir is None:
            raise MigrationPreflightError("Apply evidence paths must be explicit")
        approved = load_json_receipt(preflight_receipt)
        if family != approved.get("recovery_family"):
            raise MigrationPreflightError(
                "Recovery family differs from approved preflight"
            )
        if historical is not None and historical != approved.get("source_contract"):
            raise MigrationPreflightError(
                "Source contract differs from approved preflight"
            )
        del historical
        fence = _load_evidence_object(writer_fence) if writer_fence else None
        gate = None
        gate_release = None
        from daylily_tapdb.sequences import (
            acquire_database_writer_fence,
            release_database_writer_fence,
        )

        # Retain the physical session while its database connection gate is
        # closed, with separate apply and post-commit reconciliation transactions.
        with cli_timing(debug_timing):
            with execution, ExitStack() as session_stack:
                connection = session_stack.enter_context(
                    operator_session(cfg, isolation_level="REPEATABLE READ")
                )
                control_connection = None
                if establish_writer_fence:
                    if control_config is None:
                        raise MigrationPreflightError("Control config must be explicit")
                    control_cfg = get_db_config(config_path=control_config)
                    control_connection = session_stack.enter_context(
                        operator_session(control_cfg, isolation_level="REPEATABLE READ")
                    )
                    provider = (
                        _load_evidence_object(provider_contract)
                        if provider_contract is not None
                        else None
                    )
                    session_stack.enter_context(
                        _observer_scope(observer_config, cfg, control_cfg, provider)
                    )
                    progress("Acquiring the native database writer fence")
                    gate = acquire_database_writer_fence(
                        connection,
                        control_connection=control_connection,
                        inventory=approved["sequence_inventory"],
                        receipts_dir=receipts_dir,
                        provider_contract=provider,
                        quarantine_receipt=_load_evidence_object(quarantine_receipt)
                        if quarantine_receipt
                        else None,
                        recovery_family=family,
                    )
                    fence = gate["fence"]
                if fence is None:
                    raise MigrationPreflightError(
                        "Apply requires an explicit writer fence"
                    )
                apply_returned = False
                try:
                    with phase("migration.apply"), connection.begin():
                        result = apply_migration_preflight(
                            connection,
                            migrations_dir=migrations_dir,
                            preflight=approved,
                            target=target,
                            writer_fence=fence,
                            receipts_dir=receipts_dir,
                            progress=progress,
                        )
                        progress("Committing migration transaction")
                        apply_returned = True
                except Exception as apply_error:
                    intent = getattr(apply_error, "recovery_intent", None)
                    if not apply_returned and intent is not None:
                        with connection.begin():
                            aborted = finalize_migration_abort(
                                connection,
                                recovery_intent=intent,
                                receipts_dir=receipts_dir,
                                writer_fence=fence,
                                sequence_result=getattr(
                                    apply_error, "sequence_result", None
                                ),
                            )
                        write_json_receipt(
                            receipt,
                            {
                                "status": "aborted",
                                "recovery_completion": aborted,
                                "writer_fence": gate,
                                "database_may_remain_closed": gate is not None,
                            },
                        )
                    # Commit exceptions are ambiguous, never labelled aborted.
                    raise
                # Recovery uses the apply result and its postflight evidence.
                del approved
                progress(
                    "Migration committed. Finalizing native committed recovery evidence"
                )
                with phase("migration.reconcile"), connection.begin():
                    completion = finalize_migration_recovery(
                        connection,
                        result,
                        receipts_dir=receipts_dir,
                        writer_fence=fence,
                        progress=progress,
                    )
                if gate is not None:
                    progress("Releasing the native writer fence")
                    gate_release = release_database_writer_fence(
                        connection,
                        gate,
                        result=completion["allocator_result"],
                        receipts_dir=receipts_dir,
                        control_connection=control_connection,
                    )
                    progress("Native writer fence released")
            progress("Writing committed migration receipt")
            write_json_receipt(
                receipt,
                {
                    "migration_result": result.receipt,
                    "recovery_completion": completion,
                    "principal_binding_required": True,
                    "writer_fence_release": gate_release,
                },
            )
            progress("Committed migration receipt written")
    except CommittedMigrationMismatchError as exc:
        message = str(exc)
        if gate is not None:
            message += f" Writer fence intent {gate['intent_receipt_id']}."
        ccyo_out.error(message)
        try:
            _log_operation(env.value, "MIGRATE_COMMITTED_RECOVERY_PENDING", message)
        except OSError as log_error:
            ccyo_out.error(f"Could not write the migration operations log: {log_error}")
        raise SystemExit(1) from exc
    except Exception as exc:
        message = (
            str(exc)
            if isinstance(exc, (MigrationPreflightError, OSError, ValueError))
            else type(exc).__name__
        )
        _log_operation(env.value, "MIGRATE_FAILED", message[:200])
        ccyo_out.error(
            f"Migration refused or recovery reconciliation required: {message}"
        )
        raise SystemExit(1) from exc

    applied_names = result.receipt["applied_migrations"]
    allocator_changes = result.receipt.get("allocator_changes", [])
    _log_operation(
        env.value,
        "MIGRATE",
        ",".join(applied_names)
        or ("schema unchanged; allocators advanced" if allocator_changes else "no-op"),
    )
    ccyo_out.success(
        "Migration applied"
        if applied_names
        else (
            "Schema unchanged; reviewed allocator advances verified"
            if allocator_changes
            else "Migration verified as a true no-op"
        )
    )
    ccyo_out.print_text(f"  Receipt: {receipt}")
    ccyo_out.print_text("  Next: explicit receipt-bound db runtime-principal bind")


def _warn_legacy_backup_command(legacy: str, replacement: str, *, reason: str) -> None:
    """Emit a deprecation notice for a superseded backup command.

    Behaviour of the legacy command is deliberately unchanged -- scripts
    pinned to it keep working across the upgrade, and removal is a later
    major. Only the notice is new, and it names the specific shortcoming so
    the warning is actionable rather than nagging.
    """
    ccyo_out.warning(
        f"DEPRECATED: `{legacy}` is superseded by `{replacement}`, because "
        f"{reason}. The legacy behaviour is unchanged for now and will be "
        "removed in a future major release."
    )


@data_app.command("backup")
def db_backup(
    backup_path: Optional[Path] = typer.Option(
        None, "--output", "-o", help="Output file path"
    ),
    data_only: bool = typer.Option(
        False, "--data-only", help="Backup data only (no schema)"
    ),
):
    """Backup TAPDB data from the explicit target.

    DEPRECATED: superseded by ``tapdb backup create``.
    """
    env = Environment.target
    cfg = _get_db_config(env)

    _warn_legacy_backup_command(
        "tapdb db data backup",
        "tapdb backup create",
        reason=(
            "it captures only 5 of the 9 tables, no sequences, no functions "
            "or triggers, and cannot reach an aurora target"
        ),
    )

    ccyo_out.print_text(
        "\n[bold cyan]━━━ Backup TAPDB (explicit target) ━━━[/bold cyan]"
    )

    if not _check_db_exists(env, cfg["database"]):
        ccyo_out.error(f"Database '{cfg['database']}' does not exist")
        raise typer.Exit(1)

    # Generate output filename
    if backup_path is None:
        timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        backup_path = Path(f"tapdb_target_{timestamp}.sql")

    # Build pg_dump command
    cmd = [
        "pg_dump",
        "-h",
        cfg["host"],
        "-p",
        cfg["port"],
        "-U",
        cfg["user"],
        "-d",
        cfg["database"],
        "-f",
        str(backup_path),
        "--no-owner",
        "--no-privileges",
    ]

    # Only backup TAPDB tables
    tables = [
        "generic_template",
        "generic_instance",
        "generic_instance_lineage",
        "audit_log",
        "tapdb_identity_prefix_config",
    ]
    for table in tables:
        cmd.extend(["-t", table])

    if data_only:
        cmd.append("--data-only")

    env_vars = sanitized_libpq_environment()
    if cfg["password"]:
        env_vars["PGPASSWORD"] = cfg["password"]
    if cfg.get("hostaddr"):
        env_vars["PGHOSTADDR"] = str(cfg["hostaddr"])

    ccyo_out.warning("► Creating backup...")

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, env=env_vars)

        if result.returncode == 0:
            file_size = backup_path.stat().st_size
            size_str = (
                f"{file_size / 1024:.1f} KB"
                if file_size > 1024
                else f"{file_size} bytes"
            )

            _log_operation(env.value, "BACKUP", str(backup_path))
            ccyo_out.success(f"Backup created: {backup_path} ({size_str})")
        else:
            ccyo_out.error(f"Backup failed:\n{result.stderr}")
            raise typer.Exit(1)
    except FileNotFoundError:
        ccyo_out.error("pg_dump not found. Please install PostgreSQL client.")
        raise typer.Exit(1)


@data_app.command("restore")
def db_restore(
    input_file: Path = typer.Option(..., "--input", "-i", help="Input backup file"),
    confirm_target: Optional[str] = typer.Option(
        None,
        "--confirm-target",
        help="Required target label for destructive restore confirmation",
    ),
):
    """Restore TAPDB data into the explicit target from a backup file.

    DEPRECATED: superseded by ``tapdb backup restore``.
    """
    env = Environment.target
    cfg = _get_db_config(env)

    _warn_legacy_backup_command(
        "tapdb db data restore",
        "tapdb backup restore",
        reason=(
            "it performs no integrity verification, no compatibility check, "
            "and no sequence reconciliation before mutating the target"
        ),
    )

    ccyo_out.print_text(
        "\n[bold cyan]━━━ Restore TAPDB (explicit target) ━━━[/bold cyan]"
    )

    if not input_file.exists():
        ccyo_out.error(f"Backup file not found: {input_file}")
        raise typer.Exit(1)

    file_size = input_file.stat().st_size
    size_str = (
        f"{file_size / 1024:.1f} KB" if file_size > 1024 else f"{file_size} bytes"
    )

    ccyo_out.print_text(f"  File:     {input_file} ({size_str})")
    ccyo_out.print_text(f"  Target:   {_resolved_target_label(cfg)}")

    _require_destructive_confirmation(
        cfg,
        operation="restore data",
        confirm_target=confirm_target,
    )

    # Ensure database exists
    if not _check_db_exists(env, cfg["database"]):
        ccyo_out.error(f"Database '{cfg['database']}' does not exist")
        ccyo_out.print_text("  Create with: [cyan]tapdb db create[/cyan]")
        raise typer.Exit(1)

    ccyo_out.warning("► Restoring from backup...")

    success, psql_out = _run_psql(env, file=input_file)

    if success:
        _log_operation(env.value, "RESTORE", str(input_file))
        ccyo_out.success("Restore completed")

        # Show counts
        counts = _get_table_counts(env)
        ccyo_out.print_text("\n[bold]Restored data:[/bold]")
        for table, count in counts.items():
            ccyo_out.print_text(f"  {table}: {count} rows")
    else:
        ccyo_out.error(f"Restore failed:\n{psql_out}")
        _log_operation(env.value, "RESTORE_FAILED", psql_out[:200])
        raise typer.Exit(1)


# Core template categories (always seeded)
CORE_CATEGORIES = {"generic", "actor", "system"}

# Optional template categories (only when provided via external config packs)
# TAPDB no longer bundles non-core template packs in this repository.
OPTIONAL_CATEGORIES: set[str] = set()


def _load_template_configs(
    config_dirs: Path | list[Path], include_optional: bool = False
) -> list[dict]:
    """Load template configurations from one or more config directories."""
    del include_optional
    return _loader_load_template_configs(config_dirs)


def _find_duplicate_template_keys(
    templates: list[dict],
) -> dict[tuple[str, str, str, str], list[str]]:
    """Return duplicate template keys with source files for hard-fail checks."""
    return _loader_find_duplicate_template_keys(templates)


def _validate_template_configs(
    config_dirs: Path | list[Path], *, strict: bool, issuance_profile=None
) -> tuple[list[dict], list[_ConfigIssue]]:
    """Load and validate template config JSON files."""
    return _loader_validate_template_configs(
        config_dirs, strict=strict, issuance_profile=issuance_profile
    )


@config_app.command("validate")
def db_validate_config(
    config_path: Optional[Path] = typer.Option(
        None, "--config", "-c", help="Path to template config directory"
    ),
    strict: bool = typer.Option(
        True,
        "--strict/--no-strict",
        help=(
            "If strict, missing referenced templates"
            " are treated as errors (non-zero exit)."
        ),
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Emit machine-readable JSON report"
    ),
):
    """Validate template JSON config files (no database required)."""

    try:
        config_dirs = _resolve_seed_config_dirs(config_path)
    except FileNotFoundError as e:
        ccyo_out.error(f"{e}")
        raise typer.Exit(1)

    templates, issues = _validate_template_configs(config_dirs, strict=strict)
    errors = [i for i in issues if i.level == "error"]
    warnings = [i for i in issues if i.level == "warning"]

    if json_output:
        payload = {
            "config_dir": str(config_dirs[0]),
            "config_dirs": [str(d) for d in config_dirs],
            "strict": strict,
            "templates": len(templates),
            "errors": len(errors),
            "warnings": len(warnings),
            "issues": [
                {
                    "level": i.level,
                    "message": i.message,
                    "source_file": i.source_file,
                    "template_code": i.template_code,
                }
                for i in issues
            ],
        }
        ccyo_out.print_text(json.dumps(payload, indent=2, sort_keys=True))
        raise typer.Exit(1 if errors else 0)

    mode = "strict" if strict else "non-strict"
    ccyo_out.print_text(
        f"\n[bold cyan]━━━ Validate Template Config ({mode}) ━━━[/bold cyan]"
    )
    ccyo_out.print_text("  Config directories:")
    for directory in config_dirs:
        ccyo_out.print_text(f"    - [dim]{directory}[/dim]")
    ccyo_out.print_text(f"  Templates loaded: {len(templates)}")

    if issues:
        # Use folding for long messages so validation details are not truncated
        # (important for test output capture and operator clarity).
        table = Table(title="Config validation issues", show_lines=False, expand=True)
        table.add_column("Level", style="bold")
        table.add_column("File")
        table.add_column("Template")
        table.add_column("Message", overflow="fold")
        for i in issues:
            lvl_style = "red" if i.level == "error" else "yellow"
            table.add_row(
                f"[{lvl_style}]{i.level}[/{lvl_style}]",
                i.source_file or "",
                i.template_code or "",
                i.message,
            )
        ccyo_out.print_text(table)

    if errors:
        ccyo_out.error(
            f"\nValidation failed: {len(errors)} error(s), {len(warnings)} warning(s)"
        )
        raise typer.Exit(1)
    ccyo_out.success(f"\nValidation OK: {len(warnings)} warning(s)")


def _template_code(template: dict) -> str:
    cat = template.get("category")
    typ = template.get("type")
    sub = template.get("subtype")
    ver = template.get("version")
    return f"{cat}/{typ}/{sub}/{ver}/"


def _template_key(template: dict) -> tuple[str, str, str, str]:
    return (
        str(template.get("category", "")),
        str(template.get("type", "")),
        str(template.get("subtype", "")),
        str(template.get("version", "")),
    )


def _tapdb_connection_for_env(
    env: Environment,
    *,
    app_username: str,
    connection_role: str = "runtime",
    attribution=None,
    global_template_seed: bool = False,
) -> TAPDBConnection:
    if global_template_seed and connection_role != "operator":
        raise ValueError("Global template seeding requires the operator")
    cfg = _get_db_config(env)
    engine_type = str(cfg["engine_type"]).strip().lower()
    auth = _auth_for_connection_role(cfg, connection_role)
    region = str(cfg["region"]).strip()
    from daylily_tapdb.performance import runtime_options

    return TAPDBConnection(
        **(runtime_options(cfg) if connection_role == "runtime" else {}),
        db_hostname=f"{cfg['host']}:{cfg['port']}",
        db_hostaddr=cfg.get("hostaddr") or None,
        db_user=auth["user"],
        db_pass=auth["password"],
        secret_arn=auth["secret_arn"],
        db_name=cfg["database"],
        engine_type=engine_type,
        region=region,
        iam_auth=auth["iam_auth"],
        app_username=app_username,
        attribution=attribution,
        domain_code=str(cfg["domain_code"]),
        owner_repo_name=str(cfg["owner_repo_name"]),
        issuance_profile=cfg["issuance_profile"],
        schema_name=str(cfg["schema_name"]),
        # Core templates are global. The audit writer applies the operator's
        # transaction scope, even when the runtime login is tenant-bound.
        tenant_id=None
        if global_template_seed
        else str(cfg.get("tenant_id") or "") or None,
        additional_tenant_ids=(
            () if global_template_seed else tuple(cfg.get("additional_tenant_ids", ()))
        ),
        allow_global_rows=False
        if global_template_seed
        else bool(cfg.get("allow_global_claims")),
        config_identity=str(cfg["config_path"]),
        echo_sql=False,
        connection_role=connection_role,
        aws_profile=cfg.get("aws_profile") or None,
        sslrootcert=cfg.get("sslrootcert") or None,
        server_port=int(cfg["server_port"]) if "server_port" in cfg else None,
    )


def _create_default_admin(env: Environment, insecure_dev_defaults: bool) -> bool:
    """Create default actor-backed tapdb_admin user for development flows."""
    if not insecure_dev_defaults:
        ccyo_out.print_text(
            "  Skipping default admin creation (use --insecure-dev-defaults)"
        )
        return False

    cfg = _get_db_config(env)
    if str(cfg.get("safety_tier") or "").strip().lower() == "production":
        ccyo_out.error("  Refusing to create default admin for production safety tier")
        return False

    from daylily_tapdb.cli.user import _hash_password
    from daylily_tapdb.user_store import create_or_get

    engine_type = str(cfg["engine_type"]).strip().lower()
    auth = _auth_for_connection_role(cfg, "operator")
    region = str(cfg["region"]).strip()

    try:
        with TAPDBConnection(
            db_hostname=f"{cfg['host']}:{cfg['port']}",
            db_hostaddr=cfg.get("hostaddr") or None,
            db_user=auth["user"],
            db_pass=auth["password"],
            secret_arn=auth["secret_arn"],
            db_name=cfg["database"],
            engine_type=engine_type,
            region=region,
            iam_auth=auth["iam_auth"],
            app_username="tapdb_admin",
            domain_code=str(cfg["domain_code"]),
            owner_repo_name=str(cfg["owner_repo_name"]),
            issuance_profile=cfg["issuance_profile"],
            schema_name=str(cfg["schema_name"]),
            config_identity=str(cfg["config_path"]),
            echo_sql=False,
            connection_role="operator",
            aws_profile=cfg.get("aws_profile") or None,
            sslrootcert=cfg.get("sslrootcert") or None,
            server_port=int(cfg["server_port"]) if "server_port" in cfg else None,
        ) as conn:
            with conn.session_scope(commit=True) as session:
                user, created = create_or_get(
                    session,
                    login_identifier="tapdb_admin",
                    email="tapdb_admin",
                    display_name="TAPDB Administrator",
                    role="admin",
                    is_active=True,
                    require_password_change=True,
                    password_hash=_hash_password("passw0rd"),
                    cognito_username="tapdb_admin",
                )
        if created:
            ccyo_out.success("  Created admin user: tapdb_admin")
            return True
        ccyo_out.success(f"  Admin user already exists ({user.username})")
        return False
    except Exception as e:
        ccyo_out.error(f"  Failed to create admin user: {e}")
        return False


@data_app.command("seed")
def db_seed(
    config_path: Optional[Path] = typer.Option(
        None, "--config", "-c", help="Path to config directory"
    ),
    include_workflow: bool = typer.Option(
        False,
        "--include-workflow",
        "-w",
        help="Include optional non-core templates if present in config",
    ),
    skip_existing: bool = typer.Option(
        True,
        "--skip-existing/--overwrite",
        help="Skip existing templates; --overwrite validates immutable definitions and rejects semantic changes",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what would be seeded without making changes"
    ),
):
    """Seed TAPDB with template definitions from config files.

    By default, seeds only CORE templates (generic + actor templates, including
    generic/external_object_link).

    --include-workflow includes optional non-core template packs when present
    in the provided config directory.
    """
    env = Environment.target
    cfg = _get_db_config(env)

    mode = "core + optional packs" if include_workflow else "core only"
    ccyo_out.print_text(
        "\n[bold cyan]━━━ Seed TAPDB Templates (explicit target) ━━━[/bold cyan]"
    )
    ccyo_out.print_text(f"  Mode: {mode}")
    ccyo_out.print_text(f"  Core categories: {', '.join(sorted(CORE_CATEGORIES))}")
    if include_workflow and OPTIONAL_CATEGORIES:
        ccyo_out.print_text(
            f"  Optional categories: {', '.join(sorted(OPTIONAL_CATEGORIES))}"
        )

    # Resolve config directories (always include TAPDB core config first)
    try:
        seed_config_dirs = _resolve_seed_config_dirs(config_path)
    except FileNotFoundError as e:
        ccyo_out.error(f"{e}")
        raise SystemExit(1)

    ccyo_out.success("Seed config directories:")
    for directory in seed_config_dirs:
        ccyo_out.print_text(f"  - {directory}")

    # The seed writer uses the operator. Its preflight must authenticate the
    # same physical role and exact database before inspecting the schema.
    try:
        schema_exists = _seed_operator_schema_exists(cfg)
    except Exception as exc:
        ccyo_out.error(
            "Operator seed preflight could not verify the configured database "
            f"and schema ({type(exc).__name__})"
        )
        raise SystemExit(1) from exc
    if not schema_exists:
        ccyo_out.error("TAPDB schema not found")
        ccyo_out.print_text("  Initialize with: [cyan]tapdb db schema apply[/cyan]")
        raise SystemExit(1)

    ccyo_out.warning("► Loading template configurations...")
    from daylily_tapdb.issuance import profile_from_config

    templates, issues = _validate_template_configs(
        seed_config_dirs, strict=True, issuance_profile=profile_from_config(cfg)
    )
    errors = [issue for issue in issues if issue.level == "error"]
    warnings = [issue for issue in issues if issue.level == "warning"]
    if warnings:
        for issue in warnings:
            ccyo_out.warning(
                f"  {issue.message}"
                + (f" ({issue.source_file})" if issue.source_file else "")
            )
    if errors:
        ccyo_out.error("Template config validation failed:")
        for issue in errors:
            detail = issue.message
            if issue.source_file:
                detail += f" ({issue.source_file})"
            if issue.template_code:
                detail += f" [{issue.template_code}]"
            ccyo_out.print_text(f"  • {detail}")
        raise SystemExit(1)

    if not templates:
        ccyo_out.warning("No templates found in configured seed directories")
        return

    duplicates = _find_duplicate_template_keys(templates)
    if duplicates:
        ccyo_out.error(
            "Duplicate template keys detected across seed configs. "
            "Aborting to prevent clashing templates:"
        )
        for key, sources in sorted(duplicates.items()):
            ccyo_out.print_text(f"  • {key}")
            for source in sources:
                ccyo_out.print_text(f"      - {source}")
        raise SystemExit(1)

    ccyo_out.success(f"Found {len(templates)} template(s)")

    # Group by category for display
    by_type = {}
    for t in templates:
        st = t.get("category", "unknown")
        category_entries = by_type.get(st)
        if category_entries is None:
            category_entries = []
            by_type[st] = category_entries
        category_entries.append(t)

    ccyo_out.print_text("\n[bold]Templates by category:[/bold]")
    for st, tlist in sorted(by_type.items()):
        ccyo_out.print_text(f"  {st}: {len(tlist)}")

    if dry_run:
        ccyo_out.print_text("\n[bold]Templates to seed:[/bold]")
        for t in templates:
            ccyo_out.print_text(f"  • {_template_code(t)} ({t.get('name', '')})")
        ccyo_out.print_text("\n[dim]Dry run - no changes made.[/dim]")
        return

    ccyo_out.warning("\n► Seeding templates...")
    from uuid import uuid4

    from daylily_tapdb.runtime_principal import grant_proven_runtime_sequences
    from daylily_tapdb.security_context import Attribution

    overwrite = not skip_existing
    failed = 0
    try:
        with _tapdb_connection_for_env(
            env,
            app_username="tapdb_template_seed",
            connection_role="operator",
            global_template_seed=True,
            attribution=Attribution(
                "service",
                "daylily-tapdb",
                "template-seed",
                "tapdb-cli",
                str(uuid4()),
                "template-seed",
            ),
        ) as conn:
            # Select the snapshot before session_scope installs transaction
            # context with its first query. Do not change isolation mid-flight.
            conn.engine.update_execution_options(isolation_level="REPEATABLE READ")
            with conn.session_scope(commit=True) as session:
                summary = _loader_seed_templates(
                    session,
                    templates,
                    issuance_profile=conn.issuance_profile,
                    overwrite=overwrite,
                    core_config_dir=_loader_find_tapdb_core_config_dir(),
                    domain_code=str(cfg["domain_code"]),
                    owner_repo_name=str(cfg["owner_repo_name"]),
                    domain_registry_path=str(cfg["domain_registry_path"]),
                    prefix_registry_path=str(cfg["prefix_ownership_registry_path"]),
                    governance_authorization=cfg.get("governance_authorization"),
                )
                grant_proven_runtime_sequences(session, cfg)
    except Exception as exc:
        ccyo_out.error(f"Template seed failed: {exc}")
        raise SystemExit(1) from exc

    # Summary
    ccyo_out.print_text("\n[bold]Seed Summary:[/bold]")
    ccyo_out.print_text(f"  [green]Inserted:[/green] {summary.inserted}")
    if summary.updated:
        ccyo_out.warning(f"  Updated:  {summary.updated}")
    ccyo_out.print_text(f"  [dim]Skipped:[/dim]  {summary.skipped}")
    ccyo_out.print_text(f"  [dim]Prefixes ensured:[/dim] {summary.prefixes_ensured}")

    _log_operation(
        env.value,
        "SEED",
        "Inserted "
        f"{summary.inserted}, updated {summary.updated}, skipped {summary.skipped}, "
        f"failed {failed}",
    )

    if failed > 0:
        raise SystemExit(1)


@db_app.command("setup")
def db_setup(
    recreate: bool = typer.Option(
        False,
        "--recreate",
        help="Delete and recreate the target database before setup",
    ),
    confirm_target: Optional[str] = typer.Option(
        None,
        "--confirm-target",
        help="Required target label when --recreate is used",
    ),
    include_workflow: bool = typer.Option(
        False,
        "--include-workflow",
        "-w",
        help="Include optional non-core templates if present in config",
    ),
    insecure_dev_defaults: bool = typer.Option(
        False,
        "--insecure-dev-defaults",
        help="LOCAL/SHARED ONLY: create default admin user (tapdb_admin/passw0rd)",
    ),
):
    """Full database setup: create database, apply schema, seed templates.

    By default, seeds only CORE templates (generic + actor templates, including
    generic/external_object_link).

    --include-workflow includes optional non-core template packs when present
    in the provided config directory.

    Combines: tapdb db create + tapdb db schema apply + tapdb db data seed

    For aurora environments, the database is already created by CloudFormation,
    so the "create database" step is skipped.
    """
    env = Environment.target
    cfg = _get_db_config(env)
    is_aurora = cfg.get("engine_type") == "aurora"

    mode = "core + optional packs" if include_workflow else "core only"
    ccyo_out.print_text(
        "\n[bold cyan]━━━ TAPDB Full Setup (explicit target) ━━━[/bold cyan]"
    )
    ccyo_out.print_text(f"  Database: {cfg['database']}")
    ccyo_out.print_text(f"  Host:     {cfg['host']}:{cfg['port']}")
    if is_aurora:
        ccyo_out.warning("  Engine:   Aurora PostgreSQL")
        ccyo_out.print_text(f"  Region:   {cfg.get('region', 'us-west-2')}")
        ccyo_out.print_text("  SSL:      verify-full (enforced)")
    ccyo_out.print_text(f"  Seed mode: {mode}")

    # Step 1: Ensure database exists
    ccyo_out.print_text("\n[bold]Step 1/5: Ensure Database[/bold]")
    if recreate and is_aurora:
        ccyo_out.error("--recreate is not supported for Aurora targets.")
        raise typer.Exit(1)
    if recreate and _check_db_exists(env, cfg["database"]):
        ccyo_out.warning("  ► --recreate requested; recreating database")
        db_delete(confirm_target=confirm_target)
    db_create(owner=None)

    # Step 2: Apply schema
    ccyo_out.print_text("\n[bold]Step 2/5: Apply Schema[/bold]")
    db_schema_apply(reinitialize=recreate)

    # Step 3: Fresh schema apply records the exact packaged migration baseline.
    ccyo_out.print_text("\n[bold]Step 3/5: Record Migration Baseline[/bold]")
    ccyo_out.success("  Packaged migrations baselined by schema apply")

    # Step 4: Seed templates
    ccyo_out.print_text("\n[bold]Step 4/5: Seed Templates[/bold]")
    db_seed(
        config_path=None,
        include_workflow=include_workflow,
        skip_existing=not recreate,
        dry_run=False,
    )

    # Step 5: Create default admin user
    ccyo_out.print_text("\n[bold]Step 5/5: Create Admin User[/bold]")
    created_admin = _create_default_admin(
        env, insecure_dev_defaults=insecure_dev_defaults
    )

    # Summary
    ccyo_out.success("\n✓ TAPDB setup complete!")
    ccyo_out.print_text("\n[bold]Connection string:[/bold]")
    ccyo_out.print_text(f"  {_get_connection_string(env)}")
    if created_admin:
        ccyo_out.warning("\n⚠ Default admin credentials:")
        ccyo_out.print_text("  Username: [cyan]tapdb_admin[/cyan]")
        ccyo_out.print_text("  Password: [cyan]passw0rd[/cyan]")
        ccyo_out.print_text("  [dim](Password change required on first login)[/dim]")

    _log_operation(env.value, "SETUP", "Full setup completed")


# Shared operation entry points used by orchestrators (e.g. bootstrap).
def create_database(
    env: Environment = Environment.target,
    owner: Optional[str] = None,
) -> None:
    _ = env
    db_create(owner=owner)


def delete_database(
    env: Environment = Environment.target,
    *,
    confirm_target: Optional[str] = None,
) -> None:
    _ = env
    db_delete(confirm_target=confirm_target)


def apply_schema(
    env: Environment = Environment.target,
    reinitialize: bool = False,
) -> None:
    _ = env
    db_schema_apply(reinitialize=reinitialize)


def schema_status(env: Environment = Environment.target) -> None:
    _ = env
    db_status()


def reset_schema(
    env: Environment = Environment.target,
    *,
    confirm_target: Optional[str] = None,
) -> None:
    _ = env
    db_nuke(confirm_target=confirm_target)


def run_migrations(
    env: Environment = Environment.target,
    *,
    dry_run: bool = True,
    apply: bool = False,
    receipt: Optional[Path] = None,
    preflight_receipt: Optional[Path] = None,
    source_contract: Optional[Path] = None,
    sequence_mappings: Optional[Path] = None,
    writer_fence: Optional[Path] = None,
    receipts_dir: Optional[Path] = None,
    establish_writer_fence: bool = False,
    control_config: Optional[Path] = None,
    provider_contract: Optional[Path] = None,
    quarantine_receipt: Optional[Path] = None,
    recovery_family: Optional[Path] = None,
    observer_config: Optional[Path] = None,
) -> None:
    _ = env
    if (
        not dry_run
        and not apply
        and receipt is None
        and preflight_receipt is None
        and observer_config is None
    ):
        # Fresh schema application already writes the packaged baseline. A
        # bootstrap must never convert this convenience call into an unfenced
        # upgrade of a populated historical database.
        schema_root = _find_schema_root(required_subpath=Path("migrations"))
        expected = {item.name for item in (schema_root / "migrations").glob("*.sql")}
        ok, output = _run_psql(
            env,
            sql="SELECT COALESCE(json_agg(filename ORDER BY filename), '[]'::json) FROM _tapdb_migrations",
            connection_role="operator",
        )
        if not ok:
            raise RuntimeError("Cannot verify the packaged migration baseline")
        applied = set(json.loads(output))
        if applied != expected:
            raise RuntimeError(
                "Packaged migration baseline differs; use db schema migrate with "
                "reviewed receipts, an explicit writer fence, and external recovery storage"
            )
        ccyo_out.success("Packaged migration baseline verified; no migrations applied")
        return
    db_migrate(
        dry_run=dry_run,
        apply=apply,
        receipt=receipt,
        preflight_receipt=preflight_receipt,
        source_contract=source_contract,
        sequence_mappings=sequence_mappings,
        writer_fence=writer_fence,
        receipts_dir=receipts_dir,
        establish_writer_fence=establish_writer_fence,
        control_config=control_config,
        observer_config=observer_config,
        provider_contract=provider_contract,
        quarantine_receipt=quarantine_receipt,
        recovery_family=recovery_family,
    )


def _next_bootstrap_migration_receipt_paths() -> tuple[Path, Path]:
    """Resolve the next immutable receipt pair under this target's runtime.

    The smallest unused ordinal makes path selection deterministic for the
    current explicit target while preserving evidence from earlier bootstrap
    attempts, including a preflight whose apply failed.
    """
    runtime_dir = (
        get_config_path().resolve().parent / "runtime" / "migrations" / "receipts"
    )
    for ordinal in range(1, 1_000_000):
        stem = f"bootstrap-migrate-{ordinal:06d}"
        preflight_path = runtime_dir / f"{stem}-preflight.json"
        result_path = runtime_dir / f"{stem}-result.json"
        if not preflight_path.exists() and not result_path.exists():
            return preflight_path, result_path
    raise RuntimeError(
        f"No unused bootstrap migration receipt pair remains under {runtime_dir}"
    )


def seed_templates(
    env: Environment = Environment.target,
    config_path: Optional[Path] = None,
    include_workflow: bool = False,
    skip_existing: bool = True,
    dry_run: bool = False,
) -> None:
    _ = env
    db_seed(
        config_path=config_path,
        include_workflow=include_workflow,
        skip_existing=skip_existing,
        dry_run=dry_run,
    )
