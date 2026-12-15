"""Opt-in TapDB 18 read diagnostics on the original tiered dataset."""

from contextlib import contextmanager
from time import perf_counter

from sqlalchemy import select, text

from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.security_context import (
    configured_graph_tenant_scope,
    invocation_attribution,
)
from daylily_tapdb.services.combined_search import (
    CombinedSearchRequest,
    PropertyFilter,
    search_combined,
)
from daylily_tapdb.web.runtime import RuntimeDBConnection

from .reads import _summary, _table_reads


@contextmanager
def _session(rt, bundle):
    with rt.actor("benchmark-predicates"), RuntimeDBConnection(bundle) as web:
        web.app_username = rt.name
        web.attribution = invocation_attribution()
        with web.session_scope(
            isolation_level="REPEATABLE READ", read_only=True
        ) as session:
            yield session


def _filters(payload):
    # The first two fixture tiers restart the same random stream, so rare
    # equality can match more than one record. No selector leaves this process.
    for label, op, value in (
        ("rare", "eq", payload),
        ("common", "exists", None),
        ("absent", "eq", "absent-fragment"),
        ("rare-text", "text", payload[:32]),
        ("common-text", "text", payload[:1]),
        ("absent-text", "text", "absent-fragment"),
    ):
        operand = {} if op == "exists" else {"value": value}
        yield label, PropertyFilter(key="payload", op=op, **operand)


def _cases(objects, payload):
    filters = list(_filters(payload))
    for label, predicate in filters:
        yield f"jsonb/{label}", predicate, None
    # Positions 16..31 occupy one directed block, with edges of length one
    # and two. Both roots reach the same rare endpoint, at depths 1 and 8.
    for path, index, depth in (("direct", 30, 1), ("multi-hop", 16, 8)):
        for label, predicate in [("unfiltered", None), *filters]:
            request = CombinedSearchRequest(
                root_euid=objects[index][1],
                direction="parent_to_child",
                relationship_types=["contains"],
                max_depth=depth,
                max_nodes=250,
                max_edges=500,
                limit=50,
                filters=[] if predicate is None else [predicate],
            )
            yield f"lineage/{path}/{label}", predicate, request


def _run(session, service, scope, predicate, request):
    if request is None:
        node = generic_instance
        rows = session.scalars(
            select(node.uid)
            .where(node.is_deleted.is_(False), predicate.predicate(node))
            .order_by(node.uid)
            .limit(51)
        ).all()
        return {
            "returned": min(len(rows), 50),
            "has_next_page": int(len(rows) > 50),
            "partial": 0,
            "partial_reasons": [],
        }
    response = search_combined(
        session, service_name=service, tenant_scope=scope, request=request
    )
    walk, page = response["traversal"], response["page"]
    return {
        "returned": page["returned"],
        "has_next_page": int(page["next_cursor"] is not None),
        "partial": int(walk["truncated"]),
        "partial_reasons": [walk["reason"]] if walk["truncated"] else [],
        "visited": walk["visited"],
        "edges": walk["edges"],
        "max_match_depth": max(
            (item["depth"] for item in response["items"]), default=0
        ),
    }


_STORAGE = text("""
    SELECT relname, pg_indexes_size(relid) AS index_bytes
    FROM pg_catalog.pg_stat_user_tables
    WHERE schemaname = :schema
      AND relname IN ('generic_instance', 'generic_instance_lineage')
""")


def measure_predicates(rt, bundle, objects, repeat):
    scope = configured_graph_tenant_scope(bundle.cfg)
    with _session(rt, bundle) as session:
        payload = session.execute(
            select(generic_instance.json_addl["properties"]["payload"]).where(
                generic_instance.uid == objects[31][0],
                generic_instance.is_deleted.is_(False),
            )
        ).scalar_one()
        sizes = {
            f"{name}_index_bytes": size
            for name, size in session.execute(_STORAGE, {"schema": rt.schema})
        }
    yield {"operation": "index-storage", **sizes}
    for operation, predicate, request in _cases(objects, payload):
        samples = []
        for _ in range(repeat):
            with _session(rt, bundle) as session:
                before = _table_reads(session, rt.schema)
                start = perf_counter()
                sample = _run(session, rt.client_id, scope, predicate, request)
                sample["total_ms"] = (perf_counter() - start) * 1000
                after = _table_reads(session, rt.schema)
            delta = {k: v - before[k] for k, v in after.items()}
            sample.update(delta)
            sample["rows"] = sum(
                v for k, v in delta.items() if k.endswith(("_seq_rows", "_idx_fetch"))
            )
            samples.append(sample)
        cell = _summary(operation, samples)
        seconds = sum(sample["total_ms"] for sample in samples) / 1000
        cell.update(
            call_seconds=seconds, complete_calls_per_s=cell["complete"] / seconds
        )
        if request is not None:
            cell.update(
                max_depth=request.max_depth,
                max_nodes=request.max_nodes,
                max_edges=request.max_edges,
            )
        yield cell
