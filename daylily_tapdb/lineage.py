"""Lineage traversal utilities for TapDB instances.

Provides query helpers for navigating parent/child relationships
via the ``generic_instance_lineage`` table, including recursive
graph traversal (descendants, ancestor walks, full graph extraction).

Example::

    from daylily_tapdb.lineage import get_parent_lineages, get_child_lineages

    parents = get_parent_lineages(my_instance)
    for lin in parents:
        print(lin.parent_instance_uid, lin.child_instance_uid)

    # Recursive traversal
    from daylily_tapdb.lineage import get_all_descendants, get_lineage_graph

    descendants = get_all_descendants(session, my_instance.euid)
    graph = get_lineage_graph(session, my_instance.euid, max_depth=3)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session, object_session

from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage


class LineageQueryProxy:
    """Lightweight proxy that preserves iterable/.all() behavior for lineage queries."""

    def __init__(self, query):
        self._query = query

    def __iter__(self):
        return iter(self._query)

    def __len__(self):
        if isinstance(self._query, list):
            return len(self._query)
        return self._query.count()

    def __bool__(self):
        if isinstance(self._query, list):
            return bool(self._query)
        return self._query.first() is not None

    def all(self):
        if isinstance(self._query, list):
            return list(self._query)
        return self._query.all()

    def first(self):
        if isinstance(self._query, list):
            return self._query[0] if self._query else None
        return self._query.first()

    def count(self):
        if isinstance(self._query, list):
            return len(self._query)
        return self._query.count()

    def __getitem__(self, item):
        return self._query[item]

    def __getattr__(self, name):
        return getattr(self._query, name)


def _query_lineages_for_instance(instance, *, fk_attr_name: str) -> LineageQueryProxy:
    """Return a query-like proxy for lineage traversal using canonical TapDB FKs."""
    session: Session | None = object_session(instance)
    if session is None:
        return LineageQueryProxy([])

    lineage_attr = getattr(generic_instance_lineage, fk_attr_name)
    query = session.query(generic_instance_lineage).filter(lineage_attr == instance.uid)
    return LineageQueryProxy(query)


def get_parent_lineages(instance) -> LineageQueryProxy:
    """Return lineage rows where *instance* is the parent."""
    return _query_lineages_for_instance(instance, fk_attr_name="parent_instance_uid")


def get_child_lineages(instance) -> LineageQueryProxy:
    """Return lineage rows where *instance* is the child."""
    return _query_lineages_for_instance(instance, fk_attr_name="child_instance_uid")


def resolve_parent_instance(lineage):
    """Given a lineage row, resolve and return the parent instance."""
    session: Session | None = object_session(lineage)
    if session is None:
        return None
    instance_uid = getattr(lineage, "parent_instance_uid", None)
    if instance_uid is None:
        return None
    return (
        session.query(generic_instance)
        .filter(generic_instance.uid == instance_uid)
        .first()
    )


def resolve_child_instance(lineage):
    """Given a lineage row, resolve and return the child instance."""
    session: Session | None = object_session(lineage)
    if session is None:
        return None
    instance_uid = getattr(lineage, "child_instance_uid", None)
    if instance_uid is None:
        return None
    return (
        session.query(generic_instance)
        .filter(generic_instance.uid == instance_uid)
        .first()
    )


# ────────────────────────────────────────────────────────────────────
# Recursive graph traversal (session-based, not instance-attached)
# ────────────────────────────────────────────────────────────────────


@dataclass
class DescendantRow:
    """A single row from a recursive descendant walk."""

    euid: str
    uid: int
    json_addl: Optional[dict[str, Any]]


@dataclass
class GraphNode:
    """A node in a lineage graph traversal."""

    euid: str
    uid: int
    name: Optional[str]
    type: str
    category: str
    subtype: str
    version: str
    depth: int


@dataclass
class GraphEdge:
    """An edge in a lineage graph traversal."""

    lineage_euid: Optional[str]
    parent_euid: Optional[str]
    child_euid: Optional[str]
    relationship_type: Optional[str]


@dataclass
class LineageGraph:
    """Combined node + edge result from a graph traversal."""

    nodes: list[GraphNode]
    edges: list[GraphEdge]


_DESCENDANTS_SQL = """
WITH RECURSIVE descendants(uid) AS (
    SELECT uid FROM generic_instance WHERE euid = :root_euid AND NOT is_deleted
    UNION
    SELECT child.uid
    FROM descendants d
    JOIN generic_instance_lineage edge ON edge.parent_instance_uid = d.uid
    JOIN generic_instance child ON child.uid = edge.child_instance_uid
    WHERE NOT edge.is_deleted AND NOT child.is_deleted
)
SELECT obj.uid, obj.euid, obj.json_addl
FROM descendants d JOIN generic_instance obj USING (uid)
ORDER BY obj.created_dt DESC, obj.uid DESC
LIMIT :max_rows
"""


def get_all_descendants(
    session: Session,
    root_euid: str,
    *,
    max_rows: int = 10000,
) -> list[DescendantRow]:
    """Return the active root and each reachable active child once, including cycles.

    Args:
        session: Active SQLAlchemy session.
        root_euid: EUID of the root instance.
        max_rows: Safety limit on result size (default 10,000).

    Returns:
        List of DescendantRow (euid, uid, json_addl) ordered newest first.
    """
    rows = (
        session.execute(
            text(_DESCENDANTS_SQL),
            {"root_euid": str(root_euid), "max_rows": max_rows},
        )
        .mappings()
        .all()
    )
    return [
        DescendantRow(euid=r["euid"], uid=r["uid"], json_addl=r["json_addl"])
        for r in rows
    ]


_GRAPH_SQL = """
WITH RECURSIVE walk(uid, depth) AS (
    SELECT uid, 0 FROM generic_instance WHERE euid = :start_euid AND NOT is_deleted
    UNION
    SELECT neighbor.uid, walk.depth + 1
    FROM walk
    JOIN generic_instance_lineage edge
      ON (edge.parent_instance_uid = walk.uid OR edge.child_instance_uid = walk.uid)
    JOIN generic_instance neighbor ON neighbor.uid = CASE
      WHEN edge.parent_instance_uid = walk.uid THEN edge.child_instance_uid
      ELSE edge.parent_instance_uid END
    WHERE NOT edge.is_deleted AND NOT neighbor.is_deleted AND walk.depth < :max_depth
), reached AS (
    SELECT uid, min(depth) AS depth FROM walk GROUP BY uid
), links AS (
    SELECT edge.euid, edge.relationship_type, parent.euid AS parent_euid,
           child.euid AS child_euid, edge.child_instance_uid
    FROM generic_instance_lineage edge
    JOIN reached p ON p.uid = edge.parent_instance_uid
    JOIN reached c ON c.uid = edge.child_instance_uid
    JOIN generic_instance parent ON parent.uid = p.uid
    JOIN generic_instance child ON child.uid = c.uid
    WHERE NOT edge.is_deleted AND least(p.depth, c.depth) < :max_depth
)
SELECT obj.euid, obj.uid, obj.name, obj.type, obj.category, obj.subtype, obj.version,
       reached.depth, links.euid AS lineage_euid, links.parent_euid AS lineage_parent_euid,
       links.child_euid AS lineage_child_euid, links.relationship_type
FROM reached JOIN generic_instance obj USING (uid)
LEFT JOIN links ON links.child_instance_uid = reached.uid
ORDER BY reached.depth, obj.uid, links.euid
"""


def get_lineage_graph(
    session: Session,
    start_euid: str,
    *,
    max_depth: int = 3,
) -> LineageGraph:
    """Traverse the lineage graph bidirectionally from a starting node.

    Args:
        session: Active SQLAlchemy session.
        start_euid: EUID of the starting instance.
        max_depth: Maximum hops from the start node (default 3).

    Returns:
        LineageGraph with deduplicated nodes and edges.
    """
    rows = (
        session.execute(
            text(_GRAPH_SQL),
            {"start_euid": str(start_euid), "max_depth": int(max_depth)},
        )
        .mappings()
        .all()
    )

    seen_uids: set[int] = set()
    seen_edges: set[str] = set()
    nodes: list[GraphNode] = []
    edges: list[GraphEdge] = []

    for r in rows:
        euid = r["euid"]
        if r["uid"] not in seen_uids:
            seen_uids.add(r["uid"])
            nodes.append(
                GraphNode(
                    euid=euid,
                    uid=r["uid"],
                    name=r["name"],
                    type=r["type"],
                    category=r["category"],
                    subtype=r["subtype"],
                    version=r["version"],
                    depth=r["depth"],
                )
            )
        if r["lineage_euid"] is not None and r["lineage_euid"] not in seen_edges:
            seen_edges.add(r["lineage_euid"])
            edges.append(
                GraphEdge(
                    lineage_euid=r["lineage_euid"],
                    parent_euid=r["lineage_parent_euid"],
                    child_euid=r["lineage_child_euid"],
                    relationship_type=r["relationship_type"],
                )
            )

    return LineageGraph(nodes=nodes, edges=edges)
