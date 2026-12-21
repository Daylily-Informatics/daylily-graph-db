"""Fail-closed PostgreSQL transaction context for scope, audit, and RLS."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from sqlalchemy import String, func, literal_column, select, text

from daylily_tapdb.performance import PostgreSQLTuning

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _exact(value: Any, field: str, *, allow_empty: bool = False) -> str:
    normalized = str(value or "")
    if normalized != normalized.strip() or (not normalized and not allow_empty):
        qualifier = "exact" if allow_empty else "exact and non-empty"
        raise ValueError(f"{field} must be {qualifier}")
    if _CONTROL.search(normalized):
        raise ValueError(f"{field} must not contain control characters")
    return normalized


def canonical_additional_tenant_ids(value: Any) -> tuple[str, ...]:
    """Validate a finite UUID allowlist; never accept wildcards or inferred scope."""
    if not isinstance(value, (list, tuple)):
        raise ValueError("additional_tenant_ids must be a list of canonical UUIDs")
    tenants = []
    for tenant in value:
        if not isinstance(tenant, str) or str(uuid.UUID(tenant)) != tenant:
            raise ValueError("additional_tenant_ids must contain canonical UUIDs")
        tenants.append(tenant)
    if len(set(tenants)) != len(tenants):
        raise ValueError("additional_tenant_ids must not contain duplicates")
    return tuple(sorted(tenants))


def configured_graph_tenant_scope(
    cfg: Mapping[str, Any],
) -> frozenset[str | None] | None:
    """DAG scope for an explicitly allowlisted service, after runtime RLS admission."""
    primary = str(cfg.get("tenant_id") or "") or None
    additional = set(
        canonical_additional_tenant_ids(cfg.get("additional_tenant_ids", ()))
    )
    # Explicit native global visibility also admits ordinary shared-catalog
    # lineage for a single tenant. RLS remains the read authority; this merely
    # validates the already-visible graph against the exact configured scope.
    if not additional.difference({primary}):
        if primary is not None and cfg.get("allow_global_claims") is True:
            return frozenset({primary, None})
        return None
    return frozenset({primary, None, *additional})


@dataclass(frozen=True)
class Attribution:
    """Application-asserted initiator; PostgreSQL records its own principal.

    Never infer this envelope from the legacy display actor. Subjects are opaque
    identities, not necessarily UUIDs. Request/operation IDs are caller supplied.
    """

    actor_kind: str
    actor_issuer: str
    actor_subject: str
    service_identity: str
    request_id: str
    operation_id: str
    correction_reason: str | None = None
    version: int = 1

    def __post_init__(self) -> None:
        if (
            type(self.version) is not int
            or self.version != 1
            or self.actor_kind not in {"human", "service"}
        ):
            raise ValueError(
                "attribution requires version 1 and human/service actor_kind"
            )
        for field in (
            "actor_issuer",
            "actor_subject",
            "service_identity",
            "request_id",
            "operation_id",
        ):
            if not isinstance(getattr(self, field), str):
                raise ValueError(field + " must be a string")
            _exact(getattr(self, field), field)
        if self.correction_reason is not None:
            _exact(self.correction_reason, "correction_reason")

    def to_json(self) -> str:
        # All fields are scalar. Avoid a recursive deepcopy for every transaction.
        return json.dumps(
            {name: getattr(self, name) for name in _ATTRIBUTION_FIELDS},
            separators=(",", ":"),
        )


_ATTRIBUTION_FIELDS = tuple(sorted(Attribution.__dataclass_fields__))


# Explicit CLI/request envelopes; never connection-pool state or legacy actors.
_invocation_attribution: ContextVar[Attribution | None] = ContextVar(
    "tapdb_attribution", default=None
)


def invocation_attribution() -> Attribution | None:
    explicit = _invocation_attribution.get()
    if explicit is not None:
        return explicit
    from cli_core_yo.runtime import ContextNotInitializedError, get_context

    try:
        runtime = get_context()
    except ContextNotInitializedError:
        return None  # Native Python/HTTP caller, not a CLI invocation.
    path = runtime.invocation.get("attribution")
    if path is None:
        return None
    from pathlib import Path

    return Attribution(**json.loads(Path(path).read_text()))


def set_invocation_attribution(value: Attribution | None):
    if value is not None and not isinstance(value, Attribution):
        raise ValueError("explicit Attribution envelope required")
    return _invocation_attribution.set(value)


def reset_invocation_attribution(token):
    _invocation_attribution.reset(token)


@dataclass(frozen=True)
class TapdbTransactionContext:
    """All security-relevant state installed together inside one transaction."""

    config_identity: str
    schema_name: str
    domain_code: str
    owner_repo_name: str
    tenant_id: str | uuid.UUID | None
    actor: str
    allow_global_rows: bool = False
    additional_tenant_ids: tuple[str, ...] = ()
    attribution: Attribution | None = None

    def __post_init__(self) -> None:
        _exact(self.config_identity, "config_identity")
        _exact(self.schema_name, "schema_name")
        _exact(self.domain_code, "domain_code")
        _exact(self.owner_repo_name, "owner_repo_name")
        _exact(self.actor, "actor")
        if self.attribution is not None and not isinstance(
            self.attribution, Attribution
        ):
            raise ValueError("attribution must be an Attribution envelope")
        if self.tenant_id is not None:
            uuid.UUID(str(self.tenant_id))
        if not isinstance(self.allow_global_rows, bool):
            raise ValueError("allow_global_rows must be boolean")
        object.__setattr__(
            self,
            "additional_tenant_ids",
            canonical_additional_tenant_ids(self.additional_tenant_ids),
        )

    @property
    def tenant_setting(self) -> str:
        return "" if self.tenant_id is None else str(self.tenant_id)

    @property
    def additional_tenants_setting(self) -> str:
        return "{" + ",".join(self.additional_tenant_ids) + "}"


def is_postgresql_session(session: Any) -> bool:
    bind = getattr(session, "bind", None)
    dialect = getattr(bind, "dialect", None) or getattr(session, "dialect", None)
    return str(getattr(dialect, "name", "") or "").strip().lower() == "postgresql"


def schema_search_path(schema_name: str) -> str:
    """Render one identifier for the PostgreSQL search_path list setting."""
    if re.fullmatch(r"[a-z_][a-z0-9_]*", schema_name):
        return schema_name
    return '"' + schema_name.replace('"', '""') + '"'


def _transaction_settings(
    context: TapdbTransactionContext,
) -> tuple[tuple[str, str], ...]:
    return (
        ("TimeZone", "UTC"),
        ("DateStyle", "ISO, YMD"),
        ("search_path", schema_search_path(context.schema_name)),
        ("session.current_config_identity", context.config_identity),
        ("session.current_schema_name", context.schema_name),
        ("session.current_domain_code", context.domain_code),
        ("session.current_owner_repo_name", context.owner_repo_name),
        ("session.current_tenant_id", context.tenant_setting),
        ("session.additional_tenant_ids", context.additional_tenants_setting),
        ("session.current_username", context.actor),
        (
            "session.tapdb_attribution",
            context.attribution.to_json() if context.attribution else "",
        ),
        (
            "session.allow_global_rows",
            "true" if context.allow_global_rows else "false",
        ),
    )


def transaction_context_pgoptions(context: TapdbTransactionContext) -> str:
    """Render complete per-process libpq context for a database client.

    ``pg_dump`` opens its own database transaction, so SQLAlchemy's ``SET
    LOCAL`` state cannot flow into it. ``PGOPTIONS`` is the libpq-supported
    way to install the same explicit context at connection startup. Values
    are escaped for libpq's whitespace-separated option parser; ambient
    ``PGOPTIONS`` is deliberately replaced by the caller rather than merged.
    """

    def escaped(value: str) -> str:
        return value.replace("\\", "\\\\").replace(" ", "\\ ")

    settings = _transaction_settings(context)
    return " ".join(f"-c{name}={escaped(value)}" for name, value in settings)


# Parsing precedes installation of the target search path. Resolve every
# built-in in pg_catalog, even on a connection with an unrelated search path.
_INSTALL_CONTEXT = text("""
    SELECT pg_catalog.set_config(
        setting OPERATOR(pg_catalog.->>) 0,
        setting OPERATOR(pg_catalog.->>) 1,
        true
    ) AS applied
    FROM pg_catalog.jsonb_array_elements(CAST(:settings AS pg_catalog.jsonb))
         WITH ORDINALITY AS entries(setting, ordinal)
    ORDER BY ordinal
""")
_INSTALLED = (
    _INSTALL_CONTEXT.columns(applied=String)
    .cte("installed")
    .prefix_with("MATERIALIZED")
)
# A materialized CTE alone can be read lazily. The aggregate must consume
# every setting before its single output row evaluates the role assertion.
_RUNTIME_CONTEXT = select(func.pg_catalog.count(_INSTALLED.c.applied))


@lru_cache
def _runtime_statement(schema_name: str) -> Any:
    """Cache the statement shape only. The schema is its sole dynamic SQL identifier."""
    schema = schema_name.replace('"', '""')
    assertion = literal_column(f'"{schema}".tapdb_assert_runtime_role()')
    return _RUNTIME_CONTEXT.add_columns(assertion)


def apply_transaction_context(
    session: Any,
    context: TapdbTransactionContext,
    *,
    assert_runtime_role: bool = True,
    tuning: PostgreSQLTuning | None = None,
) -> None:
    """Install one complete transaction context or raise without fallback."""

    if not is_postgresql_session(session):
        return
    settings = _transaction_settings(context)
    if tuning is not None:
        if type(tuning) is not PostgreSQLTuning:
            raise ValueError("tuning must be a PostgreSQLTuning")
        settings += tuning.settings()
    params = {"settings": json.dumps(settings)}
    statement = (
        _runtime_statement(context.schema_name)
        if assert_runtime_role
        else _INSTALL_CONTEXT
    )
    session.execute(statement, params)


def operator_role_assertion_sql(
    *,
    schema_name: str | None = None,
    operator_user: str | None = None,
    allow_database_owner: bool = False,
    allow_create_database: bool = False,
) -> str:
    """Assert authenticated operator authority, including constrained Aurora owners.

    Database ownership is sufficient only for a lifecycle operation that has
    explicitly selected ``allow_database_owner``. It does not establish complete
    visibility through existing FORCE-RLS tables. The exact schema owner
    needs the canonical owner policy on each table. Only the retired reference
    enrollment table uses the SELECT-only policy installed by the upgrade.
    """

    def literal(value: str) -> str:
        return "'" + _exact(value, "operator target").replace("'", "''") + "'"

    schema = literal(schema_name) if schema_name is not None else "current_schema()"
    login = (
        f"session_user = {literal(operator_user)} AND "
        if operator_user is not None
        else ""
    )
    database_owner = (
        "OR EXISTS (SELECT 1 FROM pg_catalog.pg_database d "
        "WHERE d.datname = current_database() AND d.datdba = r.oid)"
        if allow_database_owner
        else ""
    )
    create_database = "OR r.rolcreatedb" if allow_create_database else ""
    return f"""DO $tapdb_operator$ BEGIN
      IF NOT ({login}session_user = current_user AND EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles r WHERE r.rolname = session_user
        AND (r.rolsuper OR r.rolbypassrls {database_owner} {create_database} OR EXISTS (
          SELECT 1 FROM pg_catalog.pg_namespace n
          WHERE n.nspname = {schema} AND n.nspowner = r.oid
          AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_class unreadable
            WHERE unreadable.relnamespace = n.oid
              AND unreadable.relkind IN ('r', 'p', 'v', 'm', 'f')
              AND NOT pg_catalog.has_table_privilege(r.oid, unreadable.oid, 'SELECT')
          )
          AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
            WHERE c.relnamespace = n.oid AND c.relrowsecurity
            AND (c.relforcerowsecurity OR c.relowner <> r.oid)
            AND (NOT EXISTS (
              SELECT 1 FROM pg_catalog.pg_policy p
              WHERE p.polrelid = c.oid AND p.polname = 'tapdb_operator_access'
              AND p.polpermissive AND p.polroles = ARRAY[r.oid]
              AND pg_catalog.pg_get_expr(p.polqual, p.polrelid) = 'true'
              AND (
                (p.polcmd = '*' AND pg_catalog.pg_get_expr(p.polwithcheck, p.polrelid) = 'true')
                OR (
                  c.relname = 'tapdb_object_reference_access' AND c.relkind = 'r'
                  AND c.relowner = r.oid AND c.relforcerowsecurity
                  AND p.polcmd = 'r' AND p.polwithcheck IS NULL
                  AND NOT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_policy other_policy
                    WHERE other_policy.polrelid = c.oid AND other_policy.oid <> p.oid
                  )
                )
              )
            ) OR EXISTS (
              SELECT 1 FROM pg_catalog.pg_policy restriction
              CROSS JOIN LATERAL unnest(restriction.polroles) policy_role(oid)
              WHERE restriction.polrelid = c.oid AND NOT restriction.polpermissive
              AND CASE WHEN policy_role.oid = 0 THEN true ELSE
                pg_catalog.pg_has_role(r.oid, policy_role.oid, 'USAGE') END
            ))
          )
        ))
      )) THEN
        RAISE EXCEPTION 'TapDB operator requires an exact authenticated owner with complete FORCE-RLS policies, or SUPERUSER or BYPASSRLS';
      END IF;
    END $tapdb_operator$"""


def assert_operator_role(
    connection: Any, *, schema_name: str | None = None, operator_user: str | None = None
) -> None:
    """Require a separately authenticated role with complete FORCE-RLS access."""

    row = connection.execute(
        text(
            "SELECT rolname, rolsuper, rolbypassrls "
            "FROM pg_catalog.pg_roles WHERE rolname = current_user"
        )
    ).one_or_none()
    if row is None:
        raise RuntimeError(
            "TapDB operator connection has no authenticated PostgreSQL role"
        )
    connection.execute(
        text(
            operator_role_assertion_sql(
                schema_name=schema_name, operator_user=operator_user
            )
        )
    )


__all__ = [
    "Attribution",
    "TapdbTransactionContext",
    "apply_transaction_context",
    "assert_operator_role",
    "is_postgresql_session",
    "operator_role_assertion_sql",
    "transaction_context_pgoptions",
]
