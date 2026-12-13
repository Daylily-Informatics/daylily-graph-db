"""Live reads of the state a manifest records.

Split out from ``service.py`` deliberately: orchestration and SQL have very
different testing needs -- these functions are the ones that must be exercised
against a real PostgreSQL, while the service around them can be driven with
fakes. (The plan's module list does not name this file; it is a cohesion split,
not new behaviour.)

Tables are enumerated from ``information_schema``, sequences from
``pg_sequences``, and EUID-bearing
tables are discovered by their ``euid_prefix``/``euid_seq`` column signature --
so a table added a year from now is captured without touching this file.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import text

from daylily_tapdb.backup.manifest import SequenceState

NATIVE_EUID_TABLES = frozenset(
    {"generic_template", "generic_instance", "generic_instance_lineage", "audit_log"}
)


def stored_euid_declaration(table: str, stored: str | None) -> str | None:
    """Decode SQL NULL only on native relations. Preserve extension evidence."""
    from daylily_tapdb.euid import binding_spec_version

    return binding_spec_version(stored) if table in NATIVE_EUID_TABLES else stored


def declared_euid_version(
    version: str | None, site: str | None, registry_revision: str | None
) -> str:
    """Resolve the same captured declaration at staging and after import."""
    from daylily_tapdb.euid import HISTORICAL_SPEC_VERSION, SPEC_VERSION

    if version == HISTORICAL_SPEC_VERSION:
        return HISTORICAL_SPEC_VERSION
    if version != SPEC_VERSION:
        raise ValueError("Unresolved EUID declaration")
    if not site or not registry_revision:
        raise ValueError("Incomplete original issuance evidence")
    return SPEC_VERSION


def quote_ident(value: str) -> str:
    """Quote a PostgreSQL identifier for interpolation into DDL/DML."""
    return '"' + str(value).replace('"', '""') + '"'


def quote_literal(value: str) -> str:
    """Quote a string *literal* for interpolation into SQL.

    Identifier quoting is not interchangeable with literal quoting: a value
    landing inside ``'...'`` needs single-quote doubling, and using
    ``quote_ident`` there would produce a syntactically valid but wrong query.
    """
    return "'" + str(value).replace("'", "''") + "'"


def server_version(session: Any) -> dict[str, Any]:
    """Return the target's version, both numeric and human-readable."""
    num = session.execute(text("SHOW server_version_num")).scalar()
    label = session.execute(text("SHOW server_version")).scalar()
    return {
        "server_version_num": int(num) if num is not None else None,
        "server_version": str(label) if label is not None else None,
    }


def list_tables(session: Any, schema_name: str) -> list[str]:
    """Return every base table in the schema, enumerated live."""
    rows = session.execute(
        text(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = :schema
              AND table_type = 'BASE TABLE'
            ORDER BY table_name
            """
        ),
        {"schema": schema_name},
    )
    return [str(row[0]) for row in rows]


def capture_row_counts(session: Any, schema_name: str) -> dict[str, int]:
    """Count every table in the schema.

    Call inside the snapshot-exporting transaction so the numbers describe the
    same instant as the dump.
    """
    counts: dict[str, int] = {}
    for table in list_tables(session, schema_name):
        statement = text(
            f"SELECT count(*) FROM {quote_ident(schema_name)}.{quote_ident(table)}"
        )
        counts[table] = int(session.execute(statement).scalar() or 0)
    return counts


def capture_sequences(
    session: Any, schema_name: str, *, target: dict[str, Any]
) -> list[SequenceState]:
    """Project the shared complete allocator inventory into manifest records."""
    from daylily_tapdb.sequences import capture_sequence_inventory

    inventory = capture_sequence_inventory(
        session, schema_name=schema_name, target=target
    )
    return [SequenceState.from_payload(item) for item in inventory["sequences"]]


def euid_bearing_tables(session: Any, schema_name: str) -> list[str]:
    """Find tables that carry EUIDs, by column signature rather than by name.

    Any table with both ``euid_prefix`` and ``euid_seq`` participates in EUID
    identity. Discovering them this way means a new EUID-bearing table is
    covered by sampling and uniqueness checks the day it is created.
    """
    rows = session.execute(
        text(
            """
            SELECT table_name
            FROM information_schema.columns
            WHERE table_schema = :schema
              AND column_name IN ('euid_prefix', 'euid_seq')
            GROUP BY table_name
            HAVING count(DISTINCT column_name) = 2
            ORDER BY table_name
            """
        ),
        {"schema": schema_name},
    )
    return [str(row[0]) for row in rows]


def capture_representative_objects(
    session: Any,
    schema_name: str,
    *,
    per_table: int = 3,
) -> list[dict[str, Any]]:
    """Sample EUIDs so a restore can be proven to resolve real objects.

    Sampling the lowest and highest ``euid_seq`` per table is deliberate: the
    highest is the row most likely to be lost if a restore silently truncates,
    and the lowest proves the oldest history survived.
    """
    samples: list[dict[str, Any]] = []
    for table in euid_bearing_tables(session, schema_name):
        qualified = f"{quote_ident(schema_name)}.{quote_ident(table)}"
        rows = session.execute(
            text(
                f"""
                (SELECT euid, euid_prefix, euid_seq,
                        to_jsonb(t)->>'euid_spec_version', to_jsonb(t)->>'euid_site',
                        to_jsonb(t)->>'euid_registry_revision' FROM {qualified} t
                 ORDER BY euid_seq ASC LIMIT :n)
                UNION
                (SELECT euid, euid_prefix, euid_seq,
                        to_jsonb(t)->>'euid_spec_version', to_jsonb(t)->>'euid_site',
                        to_jsonb(t)->>'euid_registry_revision' FROM {qualified} t
                 ORDER BY euid_seq DESC LIMIT :n)
                """
            ),
            {"n": per_table},
        )
        for row in rows:
            samples.append(
                {
                    "table": table,
                    "euid": str(row[0]),
                    "euid_prefix": str(row[1]),
                    "euid_seq": int(row[2]),
                    "euid_spec_version": stored_euid_declaration(table, row[3]),
                    "euid_site": row[4],
                    "euid_registry_revision": row[5],
                }
            )
    samples.sort(key=lambda item: (item["table"], item["euid_seq"]))
    return samples


def capture_migrations(session: Any, schema_name: str) -> list[dict[str, Any]]:
    """Return applied migration rows, or an empty list if the table is absent.

    A missing ``_tapdb_migrations`` is a legitimate state (a schema applied
    before the migration runner existed), so it is recorded as "none applied"
    rather than failing the backup.
    """
    if "_tapdb_migrations" not in list_tables(session, schema_name):
        return []
    rows = session.execute(
        text(f"SELECT * FROM {quote_ident(schema_name)}._tapdb_migrations ORDER BY 1")
    ).mappings()
    applied: list[dict[str, Any]] = []
    for row in rows:
        applied.append({key: _jsonable(value) for key, value in dict(row).items()})
    return applied


@contextmanager
def snapshot_transaction(connection_manager: Any) -> Iterator[tuple[Any, str]]:
    """Export a repeatable-read snapshot for the entire capture.

    PostgreSQL requires isolation selection before any session context query.
    Keep the exporting transaction open until the dump or inspection exits.
    An export failure ends the capture and propagates the database error.
    """
    with connection_manager.engine.connect() as connection:
        connection = connection.execution_options(isolation_level="REPEATABLE READ")
        transaction = connection.begin()
        try:
            connection_manager.install_transaction_context(connection)
            snapshot = connection.execute(
                text("SELECT pg_export_snapshot()")
            ).scalar_one()
            yield connection, snapshot
        finally:
            transaction.rollback()


def resolved_backend_address(session: Any) -> dict[str, Any]:
    """Record the server's address, or PostgreSQL's NULLs for a local socket.

    The client route used to open the snapshot stays independent of this
    observation. A server may report an unroutable VPC address.
    """
    address, port = session.execute(
        text("SELECT host(inet_server_addr()), inet_server_port()")
    ).one()
    return {"address": address, "port": port}


def _jsonable(value: Any) -> Any:
    """Coerce a database value into something JSON can hold."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


__all__ = [
    "capture_migrations",
    "capture_representative_objects",
    "capture_row_counts",
    "capture_sequences",
    "euid_bearing_tables",
    "list_tables",
    "quote_ident",
    "resolved_backend_address",
    "server_version",
    "snapshot_transaction",
]
