"""Typed in-place changes. Arbitrary migration assets stay on the full path."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from daylily_tapdb import migration_identity as legacy
from daylily_tapdb import sequences
from daylily_tapdb.backup import recovery
from daylily_tapdb.backup.receipts import OPERATION_CREATE, SURFACE_CLI, Actor
from daylily_tapdb.identity_inventory import (
    content_hash,
    physical_target,
    quote_identifier,
    require_snapshot,
    seal_receipt,
    validate_receipt,
    validate_target,
)
from daylily_tapdb.postgres_versions import POSTGRES_VERSION, POSTGRES_VERSION_NUM
from daylily_tapdb.schema_inventory import find_schema_root
from daylily_tapdb.sequence_fence import require_aurora_version
from daylily_tapdb.timing import timed

VERSION = "tapdb-typed-migration/v1"
PLAN = "tapdb-typed-plan/v1"
_TYPES = {"text", "bool", "int4", "int8", "timestamptz", "uuid"}
_ACTOR = Actor(surface=SURFACE_CLI, username="migration:tapdb")
Document = dict[str, Any]


@dataclass(frozen=True)
class MigrationRequest:
    target: Document
    descriptor: Document
    receipts_dir: Path | None = None
    recovery_point: Document | None = None
    provider_contract: Document | None = None
    recovery_family: Document | None = None
    minimum_evidence: str = "declared"
    service_label: str | None = None


def packaged_assets() -> dict[str, str]:
    """Return the exact supported release set for service authors to pin."""
    root = find_schema_root(required_subpath=Path("migrations"))
    assets = legacy._migration_assets(root / "migrations")
    if not assets:
        raise ValueError("Missing packaged migration assets")
    return {item["filename"]: item["sha256"] for item in assets}


def _fields(document: Document, keys: set[str]) -> None:
    if not isinstance(document, dict) or set(document) != keys:
        raise ValueError(f"Expected exactly these fields: {sorted(keys)}")


def _name(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch("[a-z][a-z0-9_]{0,62}", value):
        raise ValueError("Expected a simple lowercase SQL identifier")
    return value


def _operation(descriptor: Document, minimum: str) -> str:
    _fields(
        descriptor,
        {
            "schema_version",
            "class",
            "owner_repo_name",
            "schema_name",
            "assets_sha256",
            "dependencies",
            "requires",
            "operation",
        },
    )
    if descriptor["schema_version"] != VERSION:
        raise ValueError("Unsupported typed migration descriptor version")
    grade = descriptor["class"]
    op = descriptor["operation"]
    if minimum not in ("declared", grade):
        raise ValueError(
            "Cannot change declared evidence. Request full review with db schema migrate"
        )
    if grade == "M-1":
        _fields(op, set())
    elif grade == "M-2":
        _fields(op, {"add_nullable", "table", "type"})
        _name(op["table"])
        if (
            not _name(op["add_nullable"]).startswith("extra_")
            or op["type"] not in _TYPES
        ):
            raise ValueError("Expected an extra_ column with an approved built-in type")
    elif grade == "M-3":
        _fields(op, {"preview_index", "table", "column"})
        for value in op.values():
            _name(value)
    else:
        raise ValueError("M-4 or unknown change requires full db schema migrate review")
    if not isinstance(descriptor["requires"], list) or not descriptor["requires"]:
        raise ValueError("Declare at least one required column capability")
    dependencies = descriptor["dependencies"]
    if not isinstance(dependencies, list) or any(
        not isinstance(d, str) or not re.fullmatch("[0-9a-f]{64}", d)
        for d in dependencies
    ):
        raise ValueError("Declare the exact list of required typed asset digests")
    return str(grade)


def _recovery(request: MigrationRequest, target: Document) -> Document:
    point = request.recovery_point
    journal = request.receipts_dir
    if journal is None or not journal.is_absolute() or not point:
        raise ValueError(
            "A reviewed recovery point and absolute external journal are required"
        )
    keys = {
        "mode",
        "target",
        "point_id",
        "approved_by",
        "single_service_runbook",
        "coverage",
        "later_writes",
        "asset_sha256",
    }
    if point.get("mode") == "aurora":
        keys.update({"region", "cluster_resource_id"})
        pin = request.provider_contract
        if (
            target["engine_type"] != "aurora"
            or not pin
            or any(
                not pin.get(k) or point.get(k) != pin[k]
                for k in ("region", "cluster_resource_id")
            )
        ):
            raise ValueError("Aurora recovery must match the pinned cluster and region")
    elif point.get("mode") == "logical":
        keys.update({"backup_receipts_dir", "receipt_id"})
    else:
        raise ValueError("Expected a logical backup or approved Aurora recovery point")
    _fields(point, keys)
    if point["target"] != target or point["asset_sha256"] != content_hash(
        request.descriptor
    ):
        raise ValueError("Recovery approval targets another database or change")
    if point["coverage"] not in ("through_fence", "account_for_writes") or any(
        not isinstance(point[k], str) or not point[k].strip() for k in keys - {"target"}
    ):
        raise ValueError(
            "Incomplete approval, single-service procedure or later-write coverage"
        )
    if target["engine_type"] == "aurora" and not request.recovery_family:
        raise ValueError("Aurora requires its declared recovery family")
    if point["mode"] == "logical":
        if not request.service_label or not any(
            receipt.operation == OPERATION_CREATE
            and receipt.succeeded
            and receipt.backup_class == "full"
            and receipt.receipt_id == point["receipt_id"]
            and receipt.backup_id == point["point_id"]
            and receipt.target_label == request.service_label
            for receipt in recovery._history(Path(point["backup_receipts_dir"]))
        ):
            raise ValueError(
                "Missing successful full backup receipt for the selected service"
            )
    return {
        "service_label": request.service_label,
        "point": dict(point),
        "receipts_dir": str(journal),
        "provider_sha256": content_hash(request.provider_contract),
        "family_sha256": content_hash(request.recovery_family),
    }


def _relation(conn: Connection, schema: str, table: str) -> int:
    oid = conn.execute(
        text("""
        SELECT c.oid FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=:schema AND c.relname=:table AND c.relkind='r'
          AND c.relpersistence='p' AND NOT c.relispartition AND NOT c.relhassubclass
          AND c.relowner=current_user::regrole AND NOT c.relhasrules
          AND NOT EXISTS (SELECT FROM pg_catalog.pg_inherits WHERE inhrelid=c.oid)
          AND NOT EXISTS (SELECT FROM pg_catalog.pg_depend WHERE classid='pg_class'::regclass
                          AND objid=c.oid AND deptype='e')
          AND (c.relname <> '_tapdb_migrations' OR
               (NOT c.relhastriggers AND NOT c.relrowsecurity))
    """),
        {"schema": schema, "table": table},
    ).scalar_one_or_none()
    if oid is None:
        raise ValueError("Expected an owned, plain non-inherited table")
    return int(oid)


def _columns(conn: Connection, oid: int) -> Document:
    rows = conn.execute(
        text("""
        SELECT attname, atttypid::regtype::text AS type, attnotnull, atthasdef,
               attgenerated::text AS generated, attidentity::text AS identity
        FROM pg_catalog.pg_attribute WHERE attrelid=:oid AND attnum>0 AND NOT attisdropped
        ORDER BY attnum
    """),
        {"oid": oid},
    ).mappings()
    return {row["attname"]: dict(row) for row in rows}


def _catalog(conn: Connection, request: MigrationRequest, grade: str) -> Document:
    desc = request.descriptor
    schema = desc["schema_name"]
    tracker = _relation(conn, schema, "_tapdb_migrations")
    # The marker insert must be inert. Refuse additional defaults, expressions,
    # policies, constraints and nonstandard indexes on the native tracker.
    columns = _columns(conn, tracker)
    if {k: v["type"] for k, v in columns.items()} != {
        "filename": "text",
        "applied_at": "timestamp with time zone",
    } or conn.execute(
        text("""
           SELECT EXISTS (SELECT FROM pg_index WHERE indrelid=:oid AND NOT indisprimary)
               OR EXISTS (SELECT FROM pg_constraint WHERE conrelid=:oid AND contype NOT IN ('p','n'))
               OR NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid=:oid AND contype='p' AND conkey=ARRAY[1]::smallint[])
        """),
        {"oid": tracker},
    ).scalar_one():
        raise ValueError("Nonstandard migration tracker requires full review")
    history = [
        dict(r)
        for r in conn.exec_driver_sql(
            f"SELECT filename, applied_at FROM {quote_identifier(schema)}._tapdb_migrations ORDER BY filename"
        ).mappings()
    ]
    assets = packaged_assets()
    names = {row["filename"] for row in history}
    if content_hash(assets) != desc["assets_sha256"] or names != set(assets) | {
        "typed-" + d for d in desc["dependencies"]
    }:
        raise ValueError(
            "Pending, unknown or incompatible migration assets require full review"
        )
    capabilities: Document = {}

    def inspect(table: str) -> Document:
        if table not in capabilities:
            oid = _relation(conn, schema, table)
            capabilities[table] = {"oid": oid, "columns": _columns(conn, oid)}
        result: Document = capabilities[table]["columns"]
        return result

    for need in desc["requires"]:
        _fields(need, {"table", "column", "type"})
        column = inspect(_name(need["table"])).get(_name(need["column"]))
        if not column or column["type"] != need["type"]:
            raise ValueError("Missing or incompatible required capability")
    if grade != "M-1":
        if conn.execute(
            text("SELECT EXISTS (SELECT FROM pg_event_trigger WHERE evtenabled <> 'D')")
        ).scalar_one():
            raise ValueError("Enabled event triggers require full review")
        op = desc["operation"]
        table = op["table"]
        cols = inspect(table)
        if grade == "M-2" and (
            op["add_nullable"] in cols or "typed-" + content_hash(desc) in names
        ):
            raise ValueError("Column or migration marker already exists")
        if grade == "M-3" and op["column"] not in cols:
            raise ValueError("Index preview requires an existing column")
    return {
        "history_sha256": content_hash(legacy._jsonable(history)),
        "relations": capabilities,
    }


class _AllocatorConflictError(ValueError):
    """A live generator would reuse a protected allocation."""


_FULL_PATH = (
    "Use the full db schema migrate path for allocator changes. "
    "Keep all reservations and the original recovery journal."
)


def _allocator_advice(
    journal: Path, target: Document, physical: Document, family_state: Document | None
) -> Document:
    """Compare journal floors to the last local observation, never a sibling's.

    The journal is ordered locally. The family inventory list is deduplicated
    by hash, so only its floors are relevant here. A live writer may already
    have advanced any generator. This is advisory and can never authorize DDL.
    """
    retained = recovery.retained_recovery_state(journal, target=target)
    floors = list(retained["floors"])
    if family_state is not None:
        if family_state["pending"]:
            raise ValueError(
                "Reconcile pending recovery family operations before planning"
            )
        floors.extend(family_state["floors"])
    last = next(
        (
            item
            for item in reversed(retained["inventories"])
            if item["target"] == target and item["physical_target"] == physical
        ),
        None,
    )
    highest: dict[str, int] = {}
    for floor in floors:
        name = floor["name"]
        highest[name] = max(highest.get(name, -1), floor["value"])
    states = {row["name"]: row for row in last["sequences"]} if last else {}
    conflicts = []
    unknown = sorted(highest.keys() - states.keys())
    for name in sorted(highest.keys() & states.keys()):
        candidate = sequences.sequence_next_value(states[name])
        if candidate <= highest[name]:
            conflicts.append(
                {
                    "name": name,
                    "recorded_next": candidate,
                    "retained_floor": highest[name],
                }
            )
    return {
        "live_eligibility": "unknown",
        "journal_status": "retained-conflict"
        if conflicts
        else "unknown"
        if unknown or not last
        else "clear-at-observation",
        "inventory_sha256": last["sha256"] if last else None,
        "conflicts": conflicts,
        "unobserved_generators": unknown,
        "guidance": (
            "Recorded next values do not exceed retained floors. " + _FULL_PATH
            if conflicts
            else "Apply checks current floors before and under the writer fence."
        ),
    }


@timed("migration.typed_plan")
def plan_typed_migration(connection: Connection, request: MigrationRequest) -> Document:
    """Inspect catalog and history in a caller-owned repeatable read transaction."""
    return _plan(connection, request, reviewed=None)


def _plan(
    connection: Connection, request: MigrationRequest, *, reviewed: Document | None
) -> Document:
    desc = request.descriptor
    grade = _operation(desc, request.minimum_evidence)
    schema = desc["schema_name"]
    target = validate_target(request.target, schema)
    if target["owner_repo_name"] != desc["owner_repo_name"]:
        raise ValueError("Descriptor targets a different service")
    require_snapshot(connection)
    legacy._apply_operator_context(connection, target)
    connection.execute(text("SET LOCAL search_path TO pg_catalog"))
    physical = physical_target(connection, target)
    operator = connection.execute(text("SELECT current_user")).scalar_one()
    if target["engine_type"] == "aurora":
        engine_version = require_aurora_version(connection)
    elif (
        target["engine_type"] in ("compose", "local")
        and connection.exec_driver_sql(
            "SELECT current_setting('server_version_num')::int"
        ).scalar_one()
        == POSTGRES_VERSION_NUM
    ):
        engine_version = POSTGRES_VERSION
    else:
        raise ValueError("Unsupported engine or PostgreSQL version for typed migration")
    catalog = _catalog(connection, request, grade)
    family_state = None
    if grade != "M-1" and request.recovery_family:
        family = recovery.validate_recovery_family(
            request.recovery_family, required_directory=request.receipts_dir
        )
        family_state = recovery._family_state_for_member(
            family, {"target": target, "physical_target": physical}
        )
    compatibility = grade == "M-1"
    preview = grade == "M-3"
    point = None if compatibility else _recovery(request, target)
    advice = None
    if grade == "M-2" and point is not None:
        # The sealed advisory describes planning time. Replacing it during
        # apply would hide a new conflict behind a generic stale-plan error.
        # The authoritative live checks below always use the current floors.
        if reviewed is not None:
            advice = reviewed.get("allocator_eligibility")
            if not isinstance(advice, dict):
                raise ValueError(
                    "Missing allocator advisory. Review a fresh typed plan"
                )
        else:
            advice = _allocator_advice(
                Path(point["receipts_dir"]), target, physical, family_state
            )
    sealed: Document = seal_receipt(
        {
            "schema_version": PLAN,
            "class": grade,
            "descriptor": desc,
            "asset_sha256": content_hash(desc),
            "target": target,
            "physical_target": physical,
            "operator": operator,
            "engine_version": engine_version,
            "catalog": catalog,
            "minimum_evidence": request.minimum_evidence,
            "status": "compatible"
            if compatibility
            else "review-required"
            if preview or (advice and advice["conflicts"])
            else "planned",
            "recovery": point,
            "allocator_eligibility": advice,
            "sequence_mappings_sha256": content_hash(
                request.target.get("sequence_mappings")
            ),
            "lock": "catalog reads"
            if compatibility
            else "SHARE"
            if preview
            else "ACCESS EXCLUSIVE",
            "writer_fence": not compatibility,
            "row_verification_passes": 0,
            "operation_reads": "one whole relation" if preview else "none",
            "allocator_reads": "none"
            if compatibility
            else "native fence and sequence floor scans",
            "side_effects": []
            if compatibility
            else ["index"]
            if preview
            else ["nullable column", "migration marker"],
        }
    )
    return sealed


def _review(conn: Connection, request: MigrationRequest, plan: Document) -> None:
    if _plan(conn, request, reviewed=plan) != plan:
        raise ValueError("Stale typed plan. Review the current target and descriptor")


def _add_column(conn: Connection, plan: Document) -> None:
    schema = quote_identifier(plan["target"]["schema_name"])
    op = plan["descriptor"]["operation"]
    table = quote_identifier(op["table"])
    column = quote_identifier(op["add_nullable"])
    datatype = quote_identifier(op["type"])
    conn.exec_driver_sql(
        f"ALTER TABLE ONLY {schema}.{table} ADD COLUMN {column} pg_catalog.{datatype}"
    )
    conn.execute(
        text(
            f"INSERT INTO {schema}._tapdb_migrations (filename,applied_at) VALUES (:name,CURRENT_TIMESTAMP)"
        ),
        {"name": "typed-" + plan["asset_sha256"]},
    )


@timed("migration.typed_apply")
def apply_typed_migration(
    connection: Connection,
    request: MigrationRequest,
    plan: Document,
    *,
    control_connection: Connection,
) -> Document:
    """Own the two retained operator sessions' transactions through gate release."""
    validate_receipt(plan, PLAN)
    if plan.get("class") != "M-2":
        raise ValueError(
            "Only M-2 can apply. M-1 is complete at planning and M-3 needs separate review"
        )
    journal = request.receipts_dir
    if not journal:
        raise ValueError("Missing external recovery journal")
    family = request.recovery_family
    with connection.begin():
        _review(connection, request, plan)
        inv = sequences.capture_sequence_inventory(
            connection, schema_name=plan["target"]["schema_name"], target=request.target
        )
        retained = recovery.retained_recovery_state(journal, target=inv["target"])
        recovery.require_retained_definitions(inv, retained["inventories"])
        _eligible(inv, retained["floors"], family)
    gate = sequences.acquire_database_writer_fence(
        connection,
        control_connection=control_connection,
        inventory=inv,
        receipts_dir=journal,
        provider_contract=request.provider_contract,
        recovery_family=family,
    )
    state = "uncommitted"
    intent = None
    result = None
    try:
        with connection.begin():
            _review(connection, request, plan)
            sequences.validate_writer_fence(connection, inv, gate["fence"])
            intent = recovery.begin_recovery(
                journal,
                target=inv["target"],
                inventories=[inv],
                evidence={
                    "purpose": "fenced_migration",
                    "preflight_sha256": plan["sha256"],
                    "typed_asset_sha256": plan["asset_sha256"],
                },
                actor=_ACTOR,
                recovery_family=family,
            )
            recovery.observe_recovery(
                connection, journal, intent, actor=_ACTOR, inventory=inv
            )
            _eligible(inv, intent["floors"], family)
            advance = sequences.build_sequence_advance_plan(
                inv, floors=intent["floors"], recovery_family=family
            )
            _add_column(connection, plan)
            result = sequences.apply_sequence_advance_plan(
                connection, advance, writer_fence=gate["fence"], receipts_dir=journal
            )
            state = "commit uncertain"
        state = "committed"
        committed = sequences.record_sequence_advance_outcome(
            result, receipts_dir=journal, outcome="committed", actor="migration:tapdb"
        )
        terminal = recovery.finish_recovery(
            journal,
            intent,
            phase="committed",
            actor=_ACTOR,
            inventory=result["inventory"],
            reservations=result["floors"],
        )
        release = sequences.release_database_writer_fence(
            connection,
            gate,
            result=committed,
            receipts_dir=journal,
            control_connection=control_connection,
        )
    except Exception as exc:
        if state == "uncommitted" and intent is not None:
            with connection.begin():
                legacy.finalize_migration_abort(
                    connection,
                    recovery_intent=intent,
                    sequence_result=result,
                    receipts_dir=journal,
                    writer_fence=gate["fence"],
                )
        reason = (
            str(exc) if isinstance(exc, _AllocatorConflictError) else type(exc).__name__
        )
        instruction = (
            "Reconcile before retry."
            if state == "uncommitted"
            else "Do not rerun --apply. Reconcile the recorded outcome before restoring access."
        )
        raise ValueError(
            f"Typed migration {state}. Review the original writer fence and journal {journal}. "
            f"{instruction} ({reason})"
        ) from exc
    sealed: Document = seal_receipt(
        {
            "schema_version": VERSION,
            "status": "committed",
            "preflight_sha256": plan["sha256"],
            "recovery_receipt_id": terminal.receipt_id,
            "release_sha256": release["sha256"],
        }
    )
    return sealed


def _eligible(
    inventory: Document, floors: list[Document], family: Document | None
) -> None:
    verification = sequences.verify_sequence_floors(
        inventory, floors=floors, recovery_family=family
    )
    if verification["ok"]:
        return
    violations = verification["violations"]
    name = violations[0]
    state = next(s for s in inventory["sequences"] if s["name"] == name)
    floor = max(
        [f["value"] for f in verification["floors"] if f["name"] == name]
        + [
            state[k]
            for k in ("allocated_floor", "assigned_floor")
            if state[k] is not None
        ]
    )
    raise _AllocatorConflictError(
        f"Allocator conflict in {len(violations)} generator(s). "
        f"{name} next value {sequences.sequence_next_value(state)} must exceed floor {floor}. "
        + _FULL_PATH
    )
