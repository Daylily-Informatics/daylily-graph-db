"""Explicit, read-only community PostgreSQL observer for a native writer fence.

The owner retains BOTH target and control connections. The observer has no
target connection, executes no operator SQL, and never supplies credentials
to a receipt. The host administrator is part of the trusted computing base.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import text

from daylily_tapdb.postgres_versions import POSTGRES_VERSION_NUM

VERSION = "tapdb-compose-observer/v1"
_FIELDS = {
    "schema_version",
    "system_identifier",
    "server_version_num",
    "host",
    "port",
    "database",
    "database_oid",
    "control_database",
    "owner",
    "owner_oid",
    "observer",
    "observer_oid",
}


def selected(contract):
    return isinstance(contract, Mapping) and contract.get("schema_version") == VERSION


def _fail(message):
    from daylily_tapdb.sequences import SequenceProtectionError

    raise SequenceProtectionError(message)


def _contract(value, *, relocation_source=False):
    if not isinstance(value, Mapping) or set(value) != _FIELDS:
        _fail("An exact community observer contract is required")
    numbers = {
        "server_version_num",
        "port",
        "database_oid",
        "owner_oid",
        "observer_oid",
    }
    if (
        any(type(value[k]) is not int or value[k] <= 0 for k in numbers)
        or any(
            not isinstance(value[k], str)
            or not value[k].strip()
            or value[k].strip() != value[k]
            for k in _FIELDS - numbers
        )
        or value["schema_version"] != VERSION
        or not value["system_identifier"].isascii()
        or not value["system_identifier"].isdigit()
        or value["server_version_num"]
        != (160013 if relocation_source else POSTGRES_VERSION_NUM)
        or value["port"] > 65535
        or value["database"] == value["control_database"]
        or value["owner"] == value["observer"]
        or value["owner_oid"] == value["observer_oid"]
    ):
        _fail("Invalid community observer contract")
    return dict(value)


@dataclass(frozen=True)
class Observer:
    session: Any
    contract: dict
    backend: dict


_active: ContextVar[Observer | None] = ContextVar(
    "tapdb_community_observer", default=None
)


@contextmanager
def _snapshot(session):
    with session.begin():
        session.execute(text("SET LOCAL search_path = pg_catalog"))
        yield session


@contextmanager
def community_observer(
    observer_config: Path | None,
    control_cfg,
    provider_contract,
    *,
    relocation_source=False,
):
    if observer_config is None:
        if _active.get() is not None:
            _fail("Nested observer operations are unsupported")
        yield
        return

    from daylily_tapdb.cli.db_config import get_db_config
    from daylily_tapdb.runtime_principal import operator_session
    from daylily_tapdb.sequence_fence import backend_identity

    pin = _contract(provider_contract, relocation_source=relocation_source)
    if _active.get() is not None or not observer_config.is_absolute():
        _fail("Use a separate absolute observer configuration for a single operation")
    cfg = get_db_config(config_path=observer_config)
    for config, role in ((cfg, "observer"), (control_cfg, "owner")):
        if (
            config["engine_type"] != "compose"
            or config["operator_user"] != pin[role]
            or config["database"] != pin["control_database"]
            or config["host"] != pin["host"]
            or int(config["port"]) != pin["port"]
        ):
            _fail(
                "The observer and owner must authenticate on the pinned control database"
            )
    with operator_session(
        cfg, isolation_level="READ COMMITTED", read_only=True
    ) as session:
        with _snapshot(session):
            backend = backend_identity(session)
        token = _active.set(Observer(session, pin, backend))
        try:
            yield
        finally:
            _active.reset(token)


def _live_evidence(active, caller, db, oid):
    from daylily_tapdb.sequence_fence import backend_identity, role_catalog

    pin, session = active.contract, active.session
    if (db, oid) != (pin["database"], pin["database_oid"]):
        _fail("Observer is bound to a different database")
    if backend_identity(session) != active.backend:
        _fail("Observer connection changed during maintenance")
    # Correlate a physical owner backend with the administrative server's
    # view. A DNS name or a role name alone cannot identify this cluster.
    backend = backend_identity(caller)
    identity = caller.execute(
        text(
            "SELECT current_database(),session_user::text,current_user::text,"
            "inet_server_addr()::text,inet_server_port()"
        )
    ).one()
    if (
        identity[0] not in {pin["database"], pin["control_database"]}
        or tuple(identity[1:3]) != (pin["owner"], pin["owner"])
        or caller.engine.url.host != pin["host"]
        or caller.engine.url.port != pin["port"]
    ):
        _fail("The owner must authenticate directly on the pinned server")
    row = (
        session.execute(
            text("""
        SELECT c.system_identifier::text AS system_identifier,
               current_setting('server_version_num')::integer AS server_version_num,
               current_database() AS control_database, session_user::text AS observer,
               current_user::text AS effective, d.oid::bigint AS database_oid,
               d.datdba::bigint AS owner_oid, inet_server_addr()::text AS address,
               inet_server_port() AS port, a.datname AS client_db, a.usename AS client_user,
               a.backend_start AT TIME ZONE 'UTC' AS started
        FROM pg_control_system() c CROSS JOIN pg_database d CROSS JOIN pg_stat_activity a
        WHERE d.datname=:db AND a.pid=:pid AND a.backend_type='client backend'
    """),
            {"db": db, "pid": backend["pid"]},
        )
        .mappings()
        .one_or_none()
    )
    if (
        not row
        or any(
            row[k] != pin[k]
            for k in (
                "system_identifier",
                "server_version_num",
                "control_database",
                "observer",
                "database_oid",
                "owner_oid",
                "port",
            )
        )
        or row["effective"] != pin["observer"]
        or row["client_db"] != identity[0]
        or row["client_user"] != pin["owner"]
        or row["started"] is None
        or row["started"].isoformat() != backend["backend_start"]
        or not row["address"]
        or (row["address"], row["port"]) != tuple(identity[3:])
    ):
        _fail("The observer cannot identify this owner session on the pinned cluster")
    roles, memberships = role_catalog(session)
    privileged = [r for r in roles if r["rolsuper"]]
    if (
        len(privileged) != 1
        or privileged[0]["rolname"] != pin["observer"]
        or privileged[0]["oid"] != pin["observer_oid"]
        or not privileged[0]["rolcanlogin"]
        or not any(
            r["oid"] == pin["owner_oid"]
            and r["rolname"] == pin["owner"]
            and r["rolcanlogin"]
            and not r["rolsuper"]
            for r in roles
        )
        or any(pin["observer_oid"] in (m["roleid"], m["member"]) for m in memberships)
    ):
        _fail("Expected one distinct, unshared administrative observer")
    return privileged[0]


def provider(connection, target, operator_role, contract, *, relocation_source=False):
    active = _active.get()
    pin = _contract(contract, relocation_source=relocation_source)
    if (
        active is None
        or active.contract != pin
        or target["engine_type"] != "compose"
        or pin["owner"] != operator_role
        or pin["database"] != target["database"]
        or pin["host"] != target["host"]
        or pin["port"] != target["port"]
    ):
        _fail(
            "Community provider evidence needs the exact live administrative observer"
        )
    with _snapshot(active.session):
        return _live_evidence(active, connection, pin["database"], pin["database_oid"])


@contextmanager
def census_session(connection, database, database_oid):
    active = _active.get()
    if active is None:
        yield connection
        return
    with _snapshot(active.session) as admin:
        _live_evidence(active, connection, database, database_oid)
        yield admin


def preload_settings(connection, *, database_oid, operator_role, aurora):
    """Read the protected server defaults without granting the owner new privileges.

    Keep the actual owner's user-settable value. A control database or observer
    override could mask the server's startup libraries, so refuse such a view.
    The fence separately inspects target database and owner overrides.
    """
    active = _active.get()
    if active is None:
        return None
    pin = active.contract
    if aurora or operator_role != pin["owner"]:
        _fail("Startup observation requires the pinned community owner")
    with _snapshot(active.session) as admin:
        _live_evidence(active, connection, pin["database"], database_oid)
        rows = (
            admin.execute(
                text("""
            SELECT name, setting, source FROM pg_catalog.pg_settings
             WHERE name IN ('shared_preload_libraries','session_preload_libraries')
        """)
            )
            .mappings()
            .all()
        )
        if {r["name"] for r in rows} != {
            "shared_preload_libraries",
            "session_preload_libraries",
        } or any(
            r["source"]
            not in {
                "default",
                "configuration file",
                "command line",
                "environment variable",
            }
            for r in rows
        ):
            _fail("Observer cannot establish unmodified server startup settings")
        settings = {row["name"]: row["setting"] for row in rows}
    settings["local_preload_libraries"] = connection.execute(
        text("SELECT pg_catalog.current_setting('local_preload_libraries')")
    ).scalar_one()
    return settings


def require_origin(origin):
    """A recovery attempt cannot drop or swap the original observer contract."""
    prior = origin.get("provider_evidence", {}).get("provider_contract")
    active = _active.get()
    if active is not None or (
        isinstance(prior, Mapping) and prior.get("schema_version") == VERSION
    ):
        if active is None or active.contract != prior:
            _fail("Use the community observer bound into the original fence receipt")
