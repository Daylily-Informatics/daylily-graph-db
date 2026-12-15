"""Opt-in P-38 comparison on one read-only snapshot per rotation."""

from datetime import UTC, datetime
from time import perf_counter

from daylily_tapdb import debug_timing
from daylily_tapdb.security_context import configured_graph_tenant_scope
from daylily_tapdb.services.graph_payloads import (
    GraphLineageReader,
    build_graph_v2_payload,
)
from daylily_tapdb.services.object_operations import resolve_object

from .reads import _scope, _selector, _summary
from .scoring import graph_score

_PLANS = (("joined", False), ("selectin", False), ("joined", True), ("selectin", True))


def _arm(rt, session, trace, key, scope, snapshot, depth, plan):
    # Keep the same database snapshot while isolating the ORM identity map.
    session.expunge_all()
    begin = len(trace.events)
    strategy, reuse = plan
    start = perf_counter()
    obj, kind = resolve_object(session, _selector(key))
    reader = GraphLineageReader(session, endpoint_strategy=strategy, reuse_edges=reuse)
    doc = build_graph_v2_payload(
        obj,
        record_type=kind,
        service_id=rt.client_id,
        depth=depth,
        max_nodes=250,
        max_edges=500,
        snapshot_at=snapshot,
        tenant_scope=scope,
        lineage_reader=reader,
    )
    elapsed = (perf_counter() - start) * 1000
    events = trace.events[begin:]
    return doc, {
        "total_ms": elapsed,
        "nodes": len(doc["elements"]["nodes"]),
        "edges": len(doc["elements"]["edges"]),
        "page_rows": reader.page_rows,
        "reused_rows": reader.reused_rows,
        "reference_rows": reader.reference_rows,
        "reference_parents": reader.reference_parents,
        "sql_statements": sum(event["phase"] == "sql.execute" for event in events),
        **{
            name + "_ms": sum(
                event["duration_ms"]
                for event in events
                if event["phase"] == "graph." + name
            )
            for name in ("page", "references", "encode", "hash", "hydrate")
        },
        **graph_score(doc),
    }


def measure_graph(rt, db, objects, boundary, args):
    scope = configured_graph_tenant_scope(_scope(db))
    shapes = [("component", -8, 32), ("degree-128", 1, 1)]
    if len(objects) >= 10_000:
        shapes.append(("degree-8192", 1001, 1))
    for shape, index, depth in shapes:
        key = objects[index][1]
        samples = {plan: [] for plan in _PLANS}
        for iteration in range(args.repeat):
            offset = iteration % len(_PLANS)
            plans = _PLANS[offset:] + _PLANS[:offset]
            with (
                rt.actor("graph-plans"),
                debug_timing() as trace,
                db.session_scope(read_snapshot=True) as session,
            ):
                snapshot = datetime.now(UTC)
                first = None
                for plan in plans:
                    doc, metrics = _arm(
                        rt, session, trace, key, scope, snapshot, depth, plan
                    )
                    if first is None:
                        first = doc
                    elif first != doc:
                        raise RuntimeError("Graph plans produced different responses")
                    samples[plan].append(metrics)
        for (strategy, reuse), observations in samples.items():
            label = "reuse" if reuse else "reread"
            yield {
                **_summary(f"graph/{shape}/{strategy}/{label}", observations),
                "depth": depth,
                "endpoint_strategy": strategy,
                "reuse_edges": reuse,
                "debug_timing": True,
            }
