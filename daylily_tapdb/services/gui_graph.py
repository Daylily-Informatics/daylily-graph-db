"""Graph selection shared by the CLI and management API."""

from __future__ import annotations

from typing import Any

from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage
from daylily_tapdb.services.graph_payloads import (
    GraphLineageReader,
    build_graph_v2_payload,
    build_visible_graph_v2_payload,
)
from daylily_tapdb.services.object_lookup import find_object_by_euid


def read_graph(
    session: Any,
    *,
    service_id: str,
    start_euid: str,
    depth: int,
    max_nodes: int,
    max_edges: int,
    tenant_scope: frozenset[str | None] | None,
) -> dict[str, Any]:
    """Read one scoped graph snapshot inside the caller's read-only transaction."""
    if not isinstance(start_euid, str):
        raise ValueError("start_euid must be a string")
    for field, value, minimum, maximum in (
        ("depth", depth, 0, 10),
        ("max_nodes", max_nodes, 1, 1000),
        ("max_edges", max_edges, 1, 5000),
    ):
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(
                f"{field} must be an integer from {minimum} through {maximum}"
            )
    reader = GraphLineageReader(session)
    if start_euid:
        obj, record_type = find_object_by_euid(session, start_euid)
        if obj is None or record_type is None:
            raise LookupError(f"Object not found: {start_euid}")
        return build_graph_v2_payload(
            obj,
            record_type=record_type,
            service_id=service_id,
            depth=depth,
            max_nodes=max_nodes,
            max_edges=max_edges,
            tenant_scope=tenant_scope,
            lineage_reader=reader,
            include_revisions=True,
        )

    instances = (
        session.query(generic_instance)
        .filter_by(is_deleted=False)
        .order_by(generic_instance.uid.asc())
        .limit(max_nodes + 1)
        .all()
    )
    visible_uids = [int(row.uid) for row in instances[:max_nodes]]
    if visible_uids:
        lineages = (
            session.query(generic_instance_lineage)
            .filter(
                generic_instance_lineage.is_deleted.is_(False),
                generic_instance_lineage.parent_instance_uid.in_(visible_uids),
                generic_instance_lineage.child_instance_uid.in_(visible_uids),
            )
            .order_by(generic_instance_lineage.uid.asc())
            .limit(max_edges + 1)
            .all()
        )
    else:
        lineages = []
    return build_visible_graph_v2_payload(
        instances,
        lineages,
        service_id=service_id,
        max_nodes=max_nodes,
        max_edges=max_edges,
        tenant_scope=tenant_scope,
        lineage_reader=reader,
        include_revisions=True,
    )
