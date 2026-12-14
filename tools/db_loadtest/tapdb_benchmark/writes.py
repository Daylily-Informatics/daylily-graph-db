"""Native layout, transaction counter and external-reference diagnostics."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from math import ceil
from pathlib import Path
from statistics import median
from threading import local
from time import perf_counter
from uuid import uuid4

from sqlalchemy import event, select, text

from daylily_tapdb.external_references import (
    ExternalIdentifierTarget,
    ExternalLinkSpec,
    ExternalLinkWrite,
    ExternalReferenceService,
)
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.revisions import RevisionConflict
from daylily_tapdb.sequences import validate_allocator_prefix
from daylily_tapdb.services.object_operations import update_object

from .dataset import code, load
from .workloads import lookup, selector


_SIZES = (("eight", 8), ("ninetysix", 96))
_STYLES = ("initial", "override")
_ALLOCATIONS = (
    "scope",
    "select-only",
    "update",
    "instance",
    "edge",
    "layout-8",
    "layout-96",
)
_TABLES = {
    "tapdb_issuance_profile": "profile",
    "generic_instance": "instance",
    "generic_instance_lineage": "lineage",
    "audit_log": "audit",
}
_COUNTERS = text("""
    SELECT relname, seq_scan + coalesce(idx_scan, 0) AS scans,
           seq_tup_read + coalesce(idx_tup_fetch, 0) AS rows_read,
           n_tup_ins AS inserts, n_tup_upd AS updates
    FROM pg_stat_xact_user_tables
    WHERE schemaname = :schema AND relname::text = ANY(CAST(:relations AS text[]))
""")


def _positive(value):
    n = int(value)
    if n <= 0:
        raise argparse.ArgumentTypeError("Expected a positive integer")
    return n


def _offset(value):
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError("Expected a nonnegative index")
    return n


def add_commands(subparsers):
    pack = subparsers.add_parser(
        "write-templates", help="Generate the optional F-15 pack locally"
    )
    pack.add_argument("--path", required=True, type=Path)
    pack.add_argument(
        "--prefix", required=True, help="Exact allocated application prefix"
    )
    pack.set_defaults(func=write_templates)

    layout = subparsers.add_parser(
        "write-layout", help="W-6 child defaults and changed overrides"
    )
    layout.add_argument("--repeat", type=_positive, default=4)
    layout.set_defaults(func=write_serial)

    allocator = subparsers.add_parser(
        "write-allocator", help="Per-operation allocator and audit access"
    )
    allocator.add_argument("--size", type=_positive, required=True)
    allocator.add_argument("--repeat", type=_positive, default=4)
    allocator.set_defaults(func=write_serial)

    references = subparsers.add_parser(
        "write-contention", help="W-8 shared and disjoint endpoints"
    )
    references.add_argument("--size", type=_positive, required=True)
    references.add_argument("--workers", type=_positive, nargs="+", default=[1, 8])
    references.add_argument("--batches", type=_positive, default=64)
    references.add_argument("--batch-size", type=_positive, default=8)
    references.add_argument("--offset", type=_offset, default=128)
    references.add_argument("--shared-offset", type=_offset, default=16)
    references.set_defaults(func=write_contention)


def _template(subtype, prefix, properties, layouts):
    return {
        "name": f"Layout {subtype}",
        "polymorphic_discriminator": "generic_template",
        "category": "data",
        "type": "record",
        "subtype": subtype,
        "version": "1.0",
        "instance_prefix": prefix,
        "is_singleton": False,
        "bstatus": "active",
        "json_addl": {
            "description": f"Layout {subtype}",
            "properties": properties,
            "instantiation_layouts": layouts,
        },
    }


def write_templates(rt, args):
    """Produce definitions only. Native seeding owns prefix authorization."""
    if not args.path.is_absolute() or args.path.resolve().is_relative_to(
        args.out.resolve()
    ):
        return {
            "cells": [],
            "exit_code": 2,
            "error": "private_absolute_pack_path_required",
        }
    try:
        prefix = validate_allocator_prefix(args.prefix)
        definitions = []
        properties = {"placement": "block", "material": "polymer"}
        for style in _STYLES:
            leaf = "leaf" + style
            defaults = properties if style == "initial" else {}
            definitions.append(_template(leaf, prefix, defaults, []))
            for suffix, count in _SIZES:
                child = {
                    "template_code": code(leaf),
                    "count": count,
                    "name_pattern": "child {index}",
                }
                if style == "override":
                    child["json_addl"] = {"properties": properties}
                layouts = [
                    {"relationship_type": "contains", "child_templates": [child]}
                ]
                definitions.append(_template(style + suffix, prefix, {}, layouts))
        directory = args.path / "data"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (directory / "layouts.json").open("x", encoding="utf-8") as stream:
            json.dump({"templates": definitions}, stream, indent=2)
            stream.write("\n")
    except Exception as exc:
        return {"cells": [], "exit_code": 2, "error": type(exc).__name__}
    return {
        "cells": [{"operation": "W-6/templates", "definitions": len(definitions)}],
        "exit_code": 0,
    }


def _snapshot(session, schema):
    rows = session.execute(_COUNTERS, {"schema": schema, "relations": list(_TABLES)})
    return {
        f"{_TABLES[row['relname']]}_{key}": int(row[key])
        for row in rows.mappings()
        for key in ("scans", "rows_read", "inserts", "updates")
    }


def _allocation(rt, session, factory, rows, kind, index, run):
    if kind == "scope":
        return
    if kind in ("select-only", "update"):
        obj = lookup(session, rows[10 + index][1])
        if kind == "update":
            update_object(
                session,
                selector(obj.euid),
                {"name": f"Allocation {run} {index}"},
                actor=rt.name,
                dry_run=False,
                expected_revision=obj.record_revision,
            )
    elif kind == "edge":
        factory.link_instances(
            session,
            lookup(session, rows[40 + index][1]),
            lookup(session, rows[61 + index][1]),
            relationship_type=f"capacity_delta_{run}",
        )
    else:
        subtype = {"instance": "series", "layout-8": "strip", "layout-96": "plate"}[
            kind
        ]
        factory.create_instance(
            session,
            code(subtype),
            "Allocation record",
            tenant_id=rt.tenant,
            properties={"payload": "x" * 1024},
        )


def _sample(rt, db, factory, rows, kind, index, run, *, layout):
    """Count actual context calls separately from work and both counter reads."""
    measures = Counter(
        context_statements=0,
        operation_statements=0,
        template_reads=0,
        instance_writes=0,
        link_writes=0,
        update_statements=0,
        flushes=0,
    )
    phase = "context"

    def before(conn, cursor, statement, *rest):
        if phase == "context":
            measures["context_statements"] += 1
        elif phase == "work":
            measures["operation_statements"] += 1
            sql = statement.lstrip().lower()
            if sql.startswith("insert into "):
                target = sql.partition("(")[0]
                if "generic_instance_lineage" in target:
                    measures["link_writes"] += 1
                elif "generic_instance" in target:
                    measures["instance_writes"] += 1
            elif sql.startswith("update "):
                measures["update_statements"] += 1
            elif "generic_template" in sql:
                measures["template_reads"] += 1

    def flushed(session, context):
        if phase == "work":
            measures["flushes"] += 1

    event.listen(db.engine, "before_cursor_execute", before)
    try:
        with (
            rt.actor("layout-properties" if layout else "capacity-allocations"),
            db.session_scope(commit=kind not in ("scope", "select-only")) as session,
        ):
            phase = "counters"
            baseline = _snapshot(session, rt.schema)
            event.listen(session, "after_flush", flushed)
            phase = "work"
            start = perf_counter()
            if layout:
                rt.factory().create_instance(
                    session,
                    code(kind),
                    "Layout comparison",
                    tenant_id=rt.tenant,
                    properties={"payload": "x" * 1024},
                )
            else:
                _allocation(rt, session, factory, rows, kind, index, run)
                session.flush()
            measures["factory_ms" if layout else "operation_ms"] = (
                perf_counter() - start
            ) * 1000
            phase = "counters"
            observed = _snapshot(session, rt.schema)
            for key, value in observed.items():
                measures[key] = value - baseline[key]
    finally:
        event.remove(db.engine, "before_cursor_execute", before)
    measures["sql_calls"] = (
        measures["context_statements"] + measures["operation_statements"]
    )
    return measures


def _cases(layout):
    if layout:
        yield "W-6/single/0", "series", 0
        for suffix, count in _SIZES:
            for style in _STYLES:
                yield f"W-6/{style}/{count}", style + suffix, count
    else:
        for kind in _ALLOCATIONS:
            yield f"allocator/{kind}", kind, None


def write_serial(rt, args):
    cells = []
    layout = args.command == "write-layout"
    try:
        rows = []
        if not layout:
            rows, _ = load(rt, args.size)
            if 61 + args.repeat > len(rows):
                return {
                    "cells": [],
                    "error": "insufficient_allocator_records",
                    "exit_code": 2,
                }
        with rt.connect(args.pool) as db:
            allocator = None if layout else rt.factory()
            for operation, kind, children in _cases(layout):
                cell = {"operation": operation, "repeat": args.repeat, "completed": 0}
                if children is not None:
                    cell["children"] = children
                else:
                    cell["size"] = args.size
                cells.append(cell)
                observations = []
                for index in range(args.repeat):
                    observations.append(
                        _sample(
                            rt,
                            db,
                            allocator,
                            rows,
                            kind,
                            index,
                            args.run,
                            layout=layout,
                        )
                    )
                    cell["completed"] += 1
                cell.update(
                    {
                        key: median(sample[key] for sample in observations)
                        for key in observations[0]
                    }
                )
    except Exception as exc:
        return {"cells": cells, "exit_code": 2, "error": type(exc).__name__}
    return {"cells": cells, "exit_code": 0}


def _reference_batch(rt, db, trace, rows, args, style, series, index):
    """One independent transaction. Only committed link outcomes count."""
    start = perf_counter()
    trace.calls = trace.lock_calls = 0
    trace.lock_ms = 0.0
    count = args.batch_size
    first = (
        args.shared_offset if style == "shared-source" else args.offset + index * count
    )
    keys = [uid for uid, _ in rows[first : first + count]]
    try:
        with (
            rt.actor("batch-assert-reference"),
            db.session_scope(commit=True) as session,
        ):
            sources = session.scalars(
                select(generic_instance)
                .where(generic_instance.uid.in_(keys))
                .order_by(generic_instance.uid)
            ).all()
            if len(sources) != count:
                raise LookupError(
                    "The requested source batch is unavailable in this scope"
                )
            writes = []
            instant = datetime.now(UTC)
            for position, source in enumerate(sources):
                token = (
                    position if style == "shared-targets" else index * count + position
                )
                target = ExternalIdentifierTarget(
                    "catalog", "record", f"{series}_{token}", "tenant", rt.tenant
                )
                spec = ExternalLinkSpec(
                    target,
                    "references",
                    rt.client_id,
                    instant,
                    "Benchmark endpoint contention",
                )
                writes.append(ExternalLinkWrite(source, spec, source.record_revision))
            outcomes = ExternalReferenceService(session).attach_many(writes)
            counts = Counter(item.status for item in outcomes)
        observation = {"status": "completed", "items": counts}
    except RevisionConflict:
        observation = {"status": "conflict"}
    except Exception as exc:
        observation = {
            "status": "failed",
            "error": type(exc).__name__,
            "sqlstate": getattr(getattr(exc, "orig", None), "pgcode", None),
        }
    observation.update(
        elapsed_ms=(perf_counter() - start) * 1000,
        lock_ms=trace.lock_ms,
        lock_calls=trace.lock_calls,
        calls=trace.calls,
    )
    return observation


def _p95(samples, key):
    return sorted(sample[key] for sample in samples)[ceil(len(samples) * 0.95) - 1]


def _contention_cell(rt, db, trace, rows, args, workers, style):
    # Fresh opaque external values keep each cell's target set independent.
    series = uuid4().hex

    def submit(index):
        return _reference_batch(rt, db, trace, rows, args, style, series, index)

    start = perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as executor:
        samples = list(executor.map(submit, range(args.batches)))
    elapsed = perf_counter() - start
    statuses = Counter(row["status"] for row in samples)
    items = Counter()
    states = Counter()
    for row in samples:
        if row["status"] == "completed":
            items.update(row["items"])
        elif row["status"] == "failed":
            states[row["sqlstate"]] += 1
    cell = {
        "operation": f"W-8/{style}",
        "workers": workers,
        "batches": args.batches,
        "batch_size": args.batch_size,
        "size": args.size,
        "offset": args.shared_offset if style == "shared-source" else args.offset,
        "elapsed_s": elapsed,
        "p95_ms": _p95(samples, "elapsed_ms"),
        "lock_statement_p95_ms": _p95(samples, "lock_ms"),
        "sql_calls": sum(row["calls"] for row in samples),
        "lock_statements": sum(row["lock_calls"] for row in samples),
        "completed": statuses["completed"],
        "conflicts": statuses["conflict"],
        "failures": statuses["failed"],
        "deadlocks": states["40P01"],
        "serialization_failures": states["40001"],
        "created": items["created"],
        "existing": items["existing"],
        "reactivated": items["reactivated"],
        "created_per_s": items["created"] / elapsed if elapsed else None,
    }
    if statuses["failed"]:
        cell["error"] = next(
            row["error"] for row in samples if row["status"] == "failed"
        )
    return cell


def write_contention(rt, args):
    cells = []
    if (
        max(
            args.offset + args.batches * args.batch_size,
            args.shared_offset + args.batch_size,
        )
        > args.size
    ):
        return {"cells": [], "exit_code": 2, "error": "insufficient_reference_records"}

    trace = local()

    def before(conn, cursor, statement, *rest):
        trace.started = perf_counter()

    def after(conn, cursor, statement, *rest):
        trace.calls += 1
        if "FOR UPDATE" in statement:
            trace.lock_calls += 1
            trace.lock_ms += (perf_counter() - trace.started) * 1000

    try:
        rows, _ = load(rt, args.size)
        with rt.connect(args.pool) as db:
            event.listen(db.engine, "before_cursor_execute", before)
            event.listen(db.engine, "after_cursor_execute", after)
            try:
                for workers in args.workers:
                    for style in ("disjoint", "shared-source", "shared-targets"):
                        cell = _contention_cell(
                            rt, db, trace, rows, args, workers, style
                        )
                        cells.append(cell)
                        if cell["failures"]:
                            return {
                                "cells": cells,
                                "error": cell["error"],
                                "exit_code": 2,
                            }
                        if not cell["completed"]:
                            return {
                                "cells": cells,
                                "error": "all_batches_conflicted",
                                "exit_code": 1,
                            }
            finally:
                event.remove(db.engine, "before_cursor_execute", before)
                event.remove(db.engine, "after_cursor_execute", after)
    except Exception as exc:
        return {"cells": cells, "exit_code": 2, "error": type(exc).__name__}
    return {"cells": cells, "exit_code": 0}
