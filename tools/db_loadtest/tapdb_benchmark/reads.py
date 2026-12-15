"""Independent TapDB read diagnostics. Only aggregate measurements leave the worker."""

import asyncio
import json
import os
from argparse import ArgumentTypeError
from pathlib import Path
from statistics import median
from time import perf_counter
from uuid import uuid4

from daylily_tapdb.history import HistoryService
from daylily_tapdb.lineage import get_all_descendants, get_lineage_graph
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.security_context import (
    configured_graph_tenant_scope,
    invocation_attribution,
)
from daylily_tapdb.services.graph_payloads import (
    GraphLineageReader,
    build_graph_v2_payload,
    build_object_detail_v2_payload,
)
from daylily_tapdb.services.object_operations import (
    ObjectSelector,
    resolve_object,
    update_object,
)
from daylily_tapdb.services.object_search import search_objects
from sqlalchemy import event, select, text
from sqlalchemy.orm import sessionmaker

from . import dataset
from .runtime import Runtime
from .scoring import graph_score, latency_summary


def _private_file(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise ArgumentTypeError("Supply an absolute boundary file inside --state")
    return path.resolve()


def add_commands(subparsers, positive):
    groups = (
        ("read-search", _search, "Measure native search latency and table reads"),
        (
            "read-graph-plans",
            _graph_plans,
            "Compare joined, select-in and reverse-edge reuse",
        ),
        ("read-text", _text, "Compare TapDB 18 text predicate strategies"),
        ("read-predicates", _predicates, "Measure JSONB and bounded lineage search"),
        (
            "read-topology",
            _topology,
            "Commit a cycle and diamond and measure traversal",
        ),
        ("read-capture", _capture, "Save a private history boundary before growth"),
        ("read-asof", _asof, "Compare saved and current population boundaries"),
        ("read-revisions", _revisions, "Commit 200 updates and measure history reads"),
        ("read-owners", _owners, "Measure owner selection with local partitions"),
        ("read-snapshot", _snapshot, "Time two web transaction modes for graph reads"),
    )
    for name, sampler, help_text in groups:
        parser = subparsers.add_parser(name, help=help_text, description=help_text)
        sizes = dataset.TIERS[1:] if name == "read-snapshot" else dataset.TIERS
        parser.add_argument("--size", required=True, type=int, choices=sizes)
        if name in {"read-text", "read-predicates", "read-graph-plans"}:
            parser.add_argument("--repeat", required=True, type=positive)
        if name in {"read-capture", "read-asof"}:
            parser.add_argument("--boundary", required=True, type=_private_file)
        parser.set_defaults(func=run, sampler=sampler)


def run(rt: Runtime, args) -> dict:
    cells = []
    result = {"size": args.size, "cells": cells, "exit_code": 0}
    try:
        if hasattr(args, "boundary"):
            if rt.state not in args.boundary.parents or args.boundary.name in {
                "dataset.jsonl",
                "dataset.pending",
            }:
                raise ValueError(
                    "Use a distinct file inside the private state directory"
                )
        objects, boundary = dataset.load(rt, args.size)
        with rt.connect(args.pool) as db:
            cells.extend(args.sampler(rt, db, objects, boundary, args))
    except Exception as exc:
        # Native errors can contain SQL, paths, selectors or credentials.
        result.update(exit_code=2, error=type(exc).__name__)
    return result


def _summary(operation, samples):
    keys = set(samples[0])
    metrics = {}
    if "partial_reasons" in keys:
        metrics.update(latency_summary(samples))
        keys -= {"partial", "partial_reasons"}
        for field in sorted(key for key in keys if key.endswith("_ms")):
            keys.remove(field)
            for flag, prefix in ((0, ""), (1, "partial_")):
                values = [row[field] for row in samples if row["partial"] == flag]
                if values:
                    metrics[prefix + field] = median(values)
    for key in sorted(keys):
        metrics[key] = median(row[key] for row in samples)
    return {"operation": operation, "samples": len(samples), **metrics}


def _selector(key):
    return ObjectSelector(euid=key, record_type="instance")


def _scope(db):
    context = db.transaction_context()
    return {
        "domain_code": context.domain_code,
        "owner_repo_name": context.owner_repo_name,
        "tenant_id": context.tenant_setting,
        "additional_tenant_ids": context.additional_tenant_ids,
        "allow_global_claims": context.allow_global_rows,
    }


def _payload(rt, session, obj, kind, depth, tenant_scope):
    return build_graph_v2_payload(
        obj,
        record_type=kind,
        service_id=rt.client_id,
        depth=depth,
        max_nodes=250,
        max_edges=500,
        lineage_reader=GraphLineageReader(session),
        tenant_scope=tenant_scope,
    )


_COUNTERS = text("""
    SELECT relname, seq_scan, coalesce(idx_scan, 0),
           seq_tup_read, coalesce(idx_tup_fetch, 0)
    FROM pg_catalog.pg_stat_xact_user_tables
    WHERE schemaname = :schema AND relname IN
        ('generic_instance', 'generic_instance_lineage', 'generic_template')
""")


def _table_reads(session, schema):
    names = ("seq_scan", "idx_scan", "seq_rows", "idx_fetch")
    metrics = {}
    for table, *values in session.execute(_COUNTERS, {"schema": schema}):
        for name, value in zip(names, values):
            metrics[f"{table}_{name}"] = value
    return metrics


def _search(rt, db, objects, boundary, args):
    for mode, kind, term in (
        ("exact", "instance", ""),
        ("untyped", "all", ""),
        ("common", "instance", "Record"),
        ("rare", "instance", "rare-focus"),
        ("absent", "instance", "absent-fragment"),
    ):
        samples = []
        for i in range(3):
            with rt.actor("row-scan-cost"), db.session_scope() as session:
                before = _table_reads(session, rt.schema)
                start = perf_counter()
                response = search_objects(
                    session,
                    service_name=rt.client_id,
                    record_type=kind,
                    euid="" if term else objects[100 + i][1],
                    q=term,
                    limit=50,
                )
                elapsed = (perf_counter() - start) * 1000
                after = _table_reads(session, rt.schema)
            delta = {name: value - before[name] for name, value in after.items()}
            rows = sum(
                v for k, v in delta.items() if k.endswith(("_seq_rows", "_idx_fetch"))
            )
            samples.append(
                {
                    "total_ms": elapsed,
                    "returned": len(response["items"]),
                    "rows": rows,
                    **delta,
                }
            )
        yield _summary(f"W-2/{mode}", samples)


def _topology(rt, db, objects, boundary, args):
    factory = rt.factory()
    scope = configured_graph_tenant_scope(_scope(db))
    for shape, count, edges in (
        ("cycle", 16, [(i, (i + 1) % 16) for i in range(16)]),
        ("diamond", 4, [(0, 1), (0, 2), (1, 3), (2, 3)]),
    ):
        with rt.actor("shape-create"), db.session_scope(commit=True) as session:
            nodes = [
                factory.create_instance(
                    session,
                    dataset.code("series"),
                    "Topology record",
                    properties={"payload": "x" * 1024},
                    tenant_id=rt.tenant,
                    create_children=False,
                )
                for _ in range(count)
            ]
            for parent, child in edges:
                factory.link_instances(
                    session, nodes[parent], nodes[child], relationship_type="contains"
                )
            key = nodes[0].euid
        for view in ("descendants", "all-lineage", "acyclic-payload"):
            samples = []
            for _ in range(3):
                start = perf_counter()
                with rt.actor("shape-read"), db.session_scope() as session:
                    if view == "descendants":
                        sample = {
                            "nodes": len(
                                get_all_descendants(session, key, max_rows=250)
                            )
                        }
                    elif view == "all-lineage":
                        doc = get_lineage_graph(session, key, max_depth=8)
                        sample = {"nodes": len(doc.nodes), "edges": len(doc.edges)}
                    else:
                        obj, kind = resolve_object(session, _selector(key))
                        doc = _payload(rt, session, obj, kind, 8, scope)
                        sample = {
                            "nodes": len(doc["elements"]["nodes"]),
                            "edges": len(doc["elements"]["edges"]),
                            **graph_score(doc),
                            "warnings": len(doc["warnings"]),
                        }
                sample["total_ms"] = (perf_counter() - start) * 1000
                samples.append(sample)
            yield dict(
                _summary(f"W-3/{shape}/{view}", samples),
                input_records=count,
                input_links=len(edges),
            )


def _new_boundary(rt, db):
    with rt.actor("history-snapshot"), db.session_scope() as session:
        return HistoryService(session).capture_boundary()


def _capture(rt, db, objects, boundary, args):
    token = _new_boundary(rt, db)
    fd = os.open(args.boundary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump(
            {"format": 1, "target": rt.identity, "size": args.size, "boundary": token},
            output,
        )
    yield {"operation": "W-4/capture", "records": args.size}


def _history(rt, db, key, token, operation):
    start = perf_counter()
    with rt.actor("history-measure"), db.session_scope() as session:
        doc = HistoryService(session).graph_at(
            [key], boundary=token, max_depth=1, max_nodes=250
        )
        result = {
            "operation": operation,
            "samples": 1,
            "nodes": len(doc["nodes"]),
            "edges": len(doc["edges"]),
            "partial": int(not doc["complete"]),
            "bytes": len(json.dumps(doc, default=str)),
        }
    result["total_ms"] = (perf_counter() - start) * 1000
    return result


def _asof(rt, db, objects, boundary, args):
    saved = json.loads(args.boundary.read_text(encoding="utf-8"))
    if (
        saved["format"] != 1
        or saved["target"] != rt.identity
        or saved["size"] not in dataset.TIERS
        or saved["size"] >= args.size
    ):
        raise ValueError("Use an earlier capture for this same target")
    for i, earlier, current in ((0, "frozen", "8"), (1, "wide", "128")):
        key = objects[i][1]
        for name, token, size in (
            (earlier, saved["boundary"], saved["size"]),
            (current, boundary, args.size),
        ):
            yield dict(_history(rt, db, key, token, f"W-4/{name}/1"), asof_size=size)


def _revisions(rt, db, objects, boundary, args):
    seed = objects[-8][1]
    yield _history(rt, db, seed, _new_boundary(rt, db), "W-4/original")
    for design, key in (("selected", seed), ("unrelated", objects[-72][1])):
        selector = _selector(key)
        for total, increment in ((1, 1), (10, 9), (100, 90)):
            for _ in range(increment):
                with (
                    rt.actor("history-revise"),
                    db.session_scope(commit=True) as session,
                ):
                    obj, _kind = resolve_object(session, selector)
                    update_object(
                        session,
                        selector,
                        {"name": f"{uuid4()} measured"},
                        actor=rt.name,
                        dry_run=False,
                        expected_revision=obj.record_revision,
                    )
            token = _new_boundary(rt, db)
            yield _history(rt, db, seed, token, f"W-4/{design}-{total}")


def _directory(rt):
    """Use public, local DAG mounts to obtain valid manifests. No HTTP listener."""
    from daylily_tapdb.federation import DagServiceTarget
    from daylily_tapdb.web.dag_v2 import DagV2Limits, mount_tapdb_dag_surfaces
    from fastapi import FastAPI, HTTPException

    def deny_http():
        raise HTTPException(status_code=403)

    directory = {}
    for index in range(8):
        target = DagServiceTarget(
            f"{rt.client_id}.{index}", f"https://partition-{index}.invalid"
        )
        result = mount_tapdb_dag_surfaces(
            FastAPI(),
            config_path=str(rt.config),
            service_id=target.service_id,
            display_name=target.service_id,
            auth_dependency=deny_http,
            limits=DagV2Limits(8, 1000, 50),
        )
        if not result.mounted:
            raise RuntimeError("Cannot mount the local benchmark directory")
        directory[target] = result.manifest
    return directory


class _LocalOwners:
    """In-process DAG transport with disjoint SQL-visible owner partitions."""

    def __init__(self, rt, db, directory):
        self.rt = rt
        self.db = db
        self.directory = directory
        self.partition = {target: i for i, target in enumerate(directory)}
        self.manifest_calls = 0
        self.object_calls = 0

    async def manifest(self, target):
        self.manifest_calls += 1
        return self.directory[target].to_dict()

    async def object(self, target, *, euid):
        self.object_calls += 1
        return await asyncio.to_thread(self._lookup, target, euid)

    def _lookup(self, target, euid):
        with self.rt.actor("owner-lookup"), self.db.session_scope() as session:
            row = session.scalar(
                select(generic_instance).where(
                    generic_instance.uid % len(self.directory)
                    == self.partition[target],
                    generic_instance.euid == euid,
                    generic_instance.is_deleted.is_(False),
                )
            )
            if row is None:
                return None
            return build_object_detail_v2_payload(
                row,
                record_type="instance",
                service_id=target.service_id,
                outbound_lineages=[],
            )

    async def search(self, target, *, params):
        raise NotImplementedError("Owner resolution supports only exact lookup")

    async def graph(self, target, *, euid, depth, max_nodes):
        raise NotImplementedError("Owner resolution supports only exact lookup")


async def _owner_series(rt, db, inputs):
    from daylily_tapdb.federation import DagV2FederationClient

    directory = _directory(rt)
    targets = list(directory)
    cells = []
    for mode in ("local", "qualified", "all-target", "service-id"):
        transport = _LocalOwners(rt, db, directory)
        durations = []
        for uid, key in inputs:
            start = perf_counter()
            if mode == "local":
                with rt.actor("owner-lookup"), db.session_scope() as session:
                    resolve_object(session, _selector(key))
            elif mode == "all-target":
                await DagV2FederationClient(targets, transport).resolve_owner(key)
            else:
                owner = targets[uid % len(targets)]
                if mode == "qualified":
                    await DagV2FederationClient([owner], transport).resolve_owner(key)
                else:
                    client = DagV2FederationClient(targets, transport)
                    await client.resolve_owner(key, service_id=owner.service_id)
            durations.append((perf_counter() - start) * 1000)
        cells.append(
            {
                "operation": f"ID-12/{mode}",
                "samples": len(durations),
                "manifest_calls": transport.manifest_calls,
                "object_calls": transport.object_calls,
                "p50_ms": median(durations),
                "p95_ms": sorted(durations)[23],  # Nearest rank for 25 reads.
            }
        )
    return cells


def _owners(rt, db, objects, boundary, args):
    return asyncio.run(_owner_series(rt, db, objects[:25]))


def _timing_events(engine):
    """A single sample runs at a time on this command's private engine."""
    signals = {}

    @event.listens_for(engine, "before_cursor_execute")
    def statement(*_):
        signals.setdefault("first", perf_counter())
        signals["statements"] = signals.get("statements", 0) + 1

    @event.listens_for(engine, "rollback")
    def rollback(*_):
        signals["release"] = perf_counter()

    @event.listens_for(engine, "checkout")
    def checkout(*_):
        signals["checkout"] = perf_counter()

    @event.listens_for(engine, "checkin")
    def checkin(*_):
        signals["checkin"] = perf_counter()

    return signals


def _runtime_bundle(rt, db):
    from daylily_tapdb.web.runtime import RuntimeBundle

    return RuntimeBundle(
        config_path=str(rt.config),
        target_name="target",
        engine=db.engine,
        SessionFactory=sessionmaker(bind=db.engine),
        cfg=_scope(db),
        schema_name=rt.schema,
    )


def _text(rt, db, objects, boundary, args):
    from .text_search import measure_text

    yield from measure_text(rt, db, args.repeat)


def _predicates(rt, db, objects, boundary, args):
    # Keep the matched control arms independent of the TapDB 18 imports.
    from .predicates import measure_predicates

    yield from measure_predicates(rt, _runtime_bundle(rt, db), objects, args.repeat)


def _snapshot(rt, db, objects, boundary, args):
    from daylily_tapdb.services.object_lookup import find_object_by_euid
    from daylily_tapdb.web.runtime import RuntimeDBConnection

    bundle = _runtime_bundle(rt, db)
    scope = configured_graph_tenant_scope(bundle.cfg)
    signals = _timing_events(db.engine)
    modes = {
        "default": {},
        "repeatable-read": {"isolation_level": "REPEATABLE READ", "read_only": True},
    }
    for shape, index, depth, repeats in (
        ("component", -8, 8, 20),
        ("degree-128", 1, 1, 10),
        ("degree-8192", 1001, 1, 5),
    ):
        key = objects[index][1]
        samples = {mode: [] for mode in modes}
        for pair in range(repeats):
            for mode in reversed(modes) if pair % 2 else modes:
                signals.clear()
                with rt.actor("graph-snapshot"), RuntimeDBConnection(bundle) as web:
                    web.app_username = rt.name
                    web.attribution = invocation_attribution()
                    started = perf_counter()
                    with web.session_scope(**modes[mode]) as session:
                        obj, kind = find_object_by_euid(session, key)
                        doc = _payload(rt, session, obj, kind, depth, scope)
                    elapsed = (perf_counter() - started) * 1000
                samples[mode].append(
                    {
                        "total_ms": elapsed,
                        "held_ms": (signals["release"] - signals["first"]) * 1000,
                        "pool_ms": (signals["checkin"] - signals["checkout"]) * 1000,
                        "statements": signals["statements"],
                        "nodes": len(doc["elements"]["nodes"]),
                        "edges": len(doc["elements"]["edges"]),
                        **graph_score(doc),
                    }
                )
        for mode, observations in samples.items():
            yield dict(_summary(f"F-13/{shape}/{mode}", observations), depth=depth)


def _graph_plans(*args):
    from .graph_reads import measure_graph

    yield from measure_graph(*args)
