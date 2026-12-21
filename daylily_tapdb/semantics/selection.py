"""Exact active lineage selection shared by semantic reads and corrections."""

from sqlalchemy import and_, tuple_

from daylily_tapdb.services.combined_search import _live

from .rules import NativeRule, Role


def _matches(model, role: Role):
    return tuple_(model.category, model.type, model.subtype, model.version).in_(
        sorted(role.coordinates)
    )


def active_binding(
    edge,
    source,
    target,
    *,
    binding: NativeRule,
    source_role: Role,
    target_role: Role,
    root,
    tenants,
):
    """The caller joins endpoints in the declared direction and supplies scope."""
    annotation = edge.json_addl["properties"]["v0_edge"]
    if binding.writer_contract is None:
        contract = annotation.is_(None)
    else:
        contract = and_(
            annotation["contract"].astext == binding.writer_contract,
            annotation["edge_type"].astext == edge.relationship_type,
            annotation["edge_state"].astext == "active",
        )
    return and_(
        edge.relationship_type == binding.relationship_type,
        edge.version == binding.version,
        edge.bstatus == "active",
        contract,
        _live(edge, root, tenants),
        _live(source, root, tenants),
        _live(target, root, tenants),
        _matches(source, source_role),
        _matches(target, target_role),
    )
