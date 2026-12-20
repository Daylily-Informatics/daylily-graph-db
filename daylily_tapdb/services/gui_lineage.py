"""Scoped object relationship pages and guarded lineage writes."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import joinedload

from daylily_tapdb.euid import exact_euid_key
from daylily_tapdb.external_references import (
    _is_xrf_coordinates,
    _project_outbound_external_references,
)
from daylily_tapdb.graph_contracts import (
    attach_v0_edge_metadata,
    describe_lineage_contract,
    is_strict_canonical_edge_type,
)
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage
from daylily_tapdb.revisions import lock_records, require_revision
from daylily_tapdb.services.saved_queries import is_saved_definition
from daylily_tapdb.ingestion.templates import managed
from daylily_tapdb.validation.governance import assess_evidence


class LineageInputError(ValueError):
    """A relationship request has an invalid shape."""


def _page(session: Any, uid: int, *, children: bool, after: int, limit: int):
    edge = generic_instance_lineage
    endpoint = edge.child_instance if children else edge.parent_instance
    key = edge.parent_instance_uid if children else edge.child_instance_uid
    load = joinedload(endpoint)
    if children:
        # The external-reference projection validates its authoritative template.
        load = load.joinedload(generic_instance.parent_template)
    rows = (
        session.query(edge)
        .filter(key == uid, edge.is_deleted.is_(False), edge.uid > after)
        .options(load)
        .order_by(edge.uid.asc())
        .limit(limit + 1)
        .all()
    )
    return rows[:limit], rows[limit - 1].uid if len(rows) > limit else None


def _describe(lineage: generic_instance_lineage, related: generic_instance | None):
    return {
        "lineage_euid": lineage.euid,
        "related_euid": getattr(related, "euid", None),
        "related_name": getattr(related, "name", None),
        "relationship_type": lineage.relationship_type,
        "v0_edge": describe_lineage_contract(lineage),
    }


def object_relationships(
    session: Any,
    obj: Any,
    record_type: str,
    *,
    relationship_limit: int,
    children_after: int,
    parents_after: int,
) -> dict[str, Any]:
    """Read independent forward pages, including only this page's typed assertions."""
    if type(relationship_limit) is not int or not 1 <= relationship_limit <= 100:
        raise ValueError("relationship_limit must be an integer from 1 through 100")
    if any(type(v) is not int or v < 0 for v in (children_after, parents_after)):
        raise ValueError("relationship cursors must be nonnegative integers")
    children, parents = [], []
    next_children = next_parents = None
    external: dict[str, Any] = {"external_refs": [], "external_identifiers": []}
    if record_type == "instance":
        children, next_children = _page(
            session,
            obj.uid,
            children=True,
            after=children_after,
            limit=relationship_limit,
        )
        parents, next_parents = _page(
            session,
            obj.uid,
            children=False,
            after=parents_after,
            limit=relationship_limit,
        )
        external = _project_outbound_external_references(obj, lineages=children)
    return {
        "relationships": {
            "parent_of": [_describe(row, row.child_instance) for row in children],
            "child_of": [_describe(row, row.parent_instance) for row in parents],
        },
        "relationship_page": {
            "relationship_limit": relationship_limit,
            "children_after": children_after,
            "parents_after": parents_after,
            "next_children_after": next_children,
            "next_parents_after": next_parents,
        },
        **external,
    }


def _new_lineage(
    *,
    parent: generic_instance,
    child: generic_instance,
    relationship_type: str,
    coordinates: tuple[str, str, str, str],
    v0_edge: dict[str, Any] | None = None,
) -> generic_instance_lineage:
    """Construct the owner's selected lineage shape for two locked endpoints."""
    if v0_edge is None and is_strict_canonical_edge_type(relationship_type):
        raise ValueError(
            "Canonical TapDB v0 edge writes require v0_edge metadata with "
            "evidence_refs, correlation_id, and causation_id"
        )
    if v0_edge is not None:
        v0_edge = {
            **v0_edge,
            "edge_type": v0_edge.get("edge_type") or relationship_type,
            "semantic_source": v0_edge.get("semantic_source")
            or {"euid": parent.euid, "role": "source"},
            "semantic_target": v0_edge.get("semantic_target")
            or {"euid": child.euid, "role": "target"},
        }
    rel = relationship_type
    category, kind, subtype, version = coordinates
    lineage = generic_instance_lineage(
        name=f"{parent.euid}->{child.euid}:{rel}",
        polymorphic_discriminator="generic_instance_lineage",
        category=category,
        type=kind,
        subtype=subtype,
        version=version,
        bstatus="active",
        parent_instance_uid=parent.uid,
        child_instance_uid=child.uid,
        relationship_type=rel,
        parent_type=parent.polymorphic_discriminator,
        child_type=child.polymorphic_discriminator,
        tenant_id=parent.tenant_id if parent.tenant_id is not None else child.tenant_id,
        json_addl={"properties": {}},
    )
    if v0_edge is not None:
        attach_v0_edge_metadata(lineage, v0_edge)
    return lineage


def _resolve_instance(session: Any, euid: str, *, label: str) -> generic_instance:
    obj = (
        session.query(generic_instance)
        .filter_by(euid=exact_euid_key(euid), is_deleted=False)
        .one_or_none()
    )
    if obj is None:
        raise LookupError(f"{label} not found: {euid}")
    return obj


def add_object_lineage(
    session: Any,
    *,
    euid: str,
    related_euid: str,
    expected_revision: int,
    related_expected_revision: int,
    direction: str,
    relationship_type: str,
    v0_edge: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if direction not in ("parent", "child"):
        raise LineageInputError("direction must be parent or child")
    if (
        not isinstance(relationship_type, str)
        or not relationship_type.strip()
        or relationship_type != relationship_type.strip()
    ):
        raise LineageInputError("relationship_type must be nonblank exact text")
    if v0_edge is not None and not isinstance(v0_edge, dict):
        raise LineageInputError("v0_edge must be an object when supplied")
    current = _resolve_instance(session, euid, label="Object")
    related = _resolve_instance(session, related_euid, label="Related object")
    lock_records(session, [current, related])
    require_revision(current, expected_revision)
    require_revision(related, related_expected_revision)
    if current.is_deleted or related.is_deleted:
        raise LookupError("Lineage endpoint no longer exists")
    if any(
        _is_xrf_coordinates(obj) or is_saved_definition(obj) or managed(obj)
        for obj in (current, related)
    ):
        raise PermissionError("This relationship requires its dedicated native API")
    if direction == "child":
        parent, child = current, related
    else:
        parent, child = related, current
    lineage = _new_lineage(
        parent=parent,
        child=child,
        relationship_type=relationship_type,
        coordinates=("lineage", "lineage", "generic", "1.0"),
        v0_edge=v0_edge,
    )
    session.add(lineage)
    session.flush()
    assessment = assess_evidence(
        subject_ref=f"lineage:{parent.euid}->{child.euid}:{relationship_type}",
        context={
            "operation": "create_relationship",
            "relationship_type": relationship_type,
            "parent_euid": parent.euid,
            "child_euid": child.euid,
        },
    )
    return {
        "lineage_euid": getattr(lineage, "euid", None),
        "record_revision": lineage.record_revision,
        "parent_euid": parent.euid,
        "child_euid": child.euid,
        "relationship_type": relationship_type,
        "v0_edge": describe_lineage_contract(lineage),
        "assessment": assessment.to_dict(),
    }
