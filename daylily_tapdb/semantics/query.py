"""Bounded, set-oriented local explanations in one caller-owned snapshot."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from sqlalchemy import BigInteger, any_, func, literal, select, true, union_all
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql import ColumnElement

from daylily_tapdb.euid import binding_spec_version, exact_euid_key
from daylily_tapdb.external_references import _XRF_COORDS
from daylily_tapdb.models import generic_instance, generic_instance_lineage

from .program import Step, compile_predicate
from .rules import Coordinates, Name, SemanticRegistry
from .selection import active_binding

_Key = Annotated[str, Field(max_length=256), AfterValidator(exact_euid_key)]
_Filter = Callable[[Any], ColumnElement[bool]]
_Tenants = frozenset[str | None] | None


class SemanticQuery(BaseModel):
    """One full local question, with an explicit traversal and output budget."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    root_euid: _Key
    rule_version: Name
    predicate: Name
    target_role: Name | None = None
    mode: Literal["strict", "partial"] = "strict"
    max_nodes: int = Field(ge=1, le=10_000)
    max_edges: int = Field(ge=1, le=50_000)
    max_depth: int = Field(ge=1, le=32)
    max_results: int = Field(ge=1, le=10_000)


class ExplainQuery(SemanticQuery):
    """A single proposed visible conclusion, evaluated afresh."""

    target_euid: _Key


@dataclass(frozen=True, kw_only=True)
class SemanticVisibility:
    """Trusted service predicates applied before any discovery or limit.

    Both functions consume a mapped SQLAlchemy entity or alias. No policy
    comes from a request field. A host that cannot cover the requested scope
    may signal a gap without revealing what is restricted.
    """

    instance: _Filter
    lineage: _Filter
    coverage_complete: bool = True

    @classmethod
    def rls_only(cls) -> SemanticVisibility:
        """Explicit opt-in when database row security is the entire host policy."""
        return cls(instance=lambda _: true(), lineage=lambda _: true())


class SemanticIncompleteError(RuntimeError):
    """Strict mode withheld the answer. No result rows or totals are attached."""

    def __init__(self, meta: dict):
        super().__init__("incomplete semantic coverage")
        self.meta = meta


@dataclass(frozen=True)
class _Node:
    uid: int
    euid: str
    revision: int
    spec: str
    coordinates: Coordinates

    @classmethod
    def from_row(cls, row) -> _Node:
        return cls(
            row.uid,
            row.euid,
            row.record_revision,
            binding_spec_version(row.euid_spec_version),
            (row.category, row.type, row.subtype, row.version),
        )

    @property
    def template(self) -> str:
        return "/".join(self.coordinates) + "/"


@dataclass(frozen=True)
class _Hop:
    uid: int
    row: dict


_Path = tuple[_Hop, ...]


def _order(path: _Path) -> tuple:
    return len(path), tuple(hop.uid for hop in path)


def _direct(path: _Path, predicate: str) -> bool:
    return len(path) == 1 and path[0].row["predicate"] == predicate


def _node_columns(model):
    return (
        model.uid,
        model.euid,
        model.record_revision,
        model.euid_spec_version,
        model.category,
        model.type,
        model.subtype,
        model.version,
    )


def _select_step(index, step, origins, root, tenants, visibility):
    """Fetch only visible matching edges. A role is tested at both ends."""
    edge = generic_instance_lineage
    source, target = aliased(generic_instance), aliased(generic_instance)
    origin, destination = edge.parent_instance_uid, edge.child_instance_uid
    if step.direction == "child_to_parent":
        origin, destination = destination, origin
    return (
        select(
            literal(index).label("mapping_index"),
            origin.label("origin_uid"),
            edge.uid.label("edge_uid"),
            edge.euid.label("edge_euid"),
            edge.record_revision.label("edge_revision"),
            edge.euid_spec_version.label("edge_spec"),
            *_node_columns(target),
        )
        .select_from(edge)
        .join(source, source.uid == origin)
        .join(target, target.uid == destination)
        .where(
            origin == any_(literal(list(origins), type_=ARRAY(BigInteger))),
            active_binding(
                edge,
                source,
                target,
                binding=step.rule,
                source_role=step.source,
                target_role=step.target,
                root=root,
                tenants=tenants,
            ),
            visibility.lineage(edge),
            visibility.instance(source),
            visibility.instance(target),
        )
    )


def _hop(source: _Node, target: _Node, step: Step, row) -> _Hop:
    return _Hop(
        row.edge_uid,
        {
            "predicate": step.rule.predicate,
            "relationship_type": step.rule.relationship_type,
            "version": step.rule.version,
            "writer_contract": step.rule.writer_contract,
            "direction": step.direction,
            "source_role": step.source.name,
            "source_euid": source.euid,
            "source_revision": source.revision,
            "source_euid_spec_version": source.spec,
            "source_template": source.template,
            "lineage_euid": row.edge_euid,
            "lineage_revision": row.edge_revision,
            "lineage_euid_spec_version": binding_spec_version(row.edge_spec),
            "target_role": step.target.name,
            "target_euid": target.euid,
            "target_revision": target.revision,
            "target_euid_spec_version": target.spec,
            "target_template": target.template,
        },
    )


def _evaluate(session, request, registry, tenant_scope, visibility, target_euid):
    if request.rule_version != registry.version:
        raise ValueError("unknown rule version")
    program = compile_predicate(registry, request.predicate)
    roles = {role.name: role.coordinates for role in registry.roles}
    if request.target_role is not None and request.target_role not in roles:
        raise ValueError("unknown target role")
    node = generic_instance
    root = session.execute(
        select(
            *_node_columns(node),
            node.domain_code,
            node.issuer_app_code,
            node.tenant_id,
            func.transaction_timestamp().label("snapshot_at"),
        ).where(
            node.euid == request.root_euid,
            node.is_deleted.is_(False),
            visibility.instance(node),
        )
    ).one_or_none()
    if root is None or not root.domain_code or not root.issuer_app_code:
        raise LookupError("semantic root not found")
    tenant = str(root.tenant_id) if root.tenant_id is not None else None
    tenants = frozenset({tenant}) if tenant_scope is None else tenant_scope
    if tenant not in tenants:
        raise LookupError("semantic root not found")

    nodes = {root.uid: _Node.from_row(root)}
    frontier: dict[tuple[int, int], _Path] = {(root.uid, 0): ()}
    visited = set(frontier)
    answers: dict[int, _Path] = {}
    reasons: set[str] = set()
    remaining = request.max_edges
    for depth in range(request.max_depth + 1):
        # Group all roots at this hop by native binding. One query per layer,
        # even when hundreds of members converge on the same specimen.
        groups = defaultdict(lambda: defaultdict(list))
        for (uid, state), path in frontier.items():
            for step, dest in program[state].steps:
                if nodes[uid].coordinates in step.source.coordinates:
                    groups[step][uid].append((dest, path))
        if not groups:
            break
        steps = list(groups)
        scans = [
            _select_step(index, step, groups[step], root, tenants, visibility)
            for index, step in enumerate(steps)
        ]
        matches = union_all(*scans).subquery()
        rows = session.execute(
            select(matches)
            .order_by(matches.c.edge_uid, matches.c.mapping_index)
            .limit(remaining + 1)
        )
        following: dict[tuple[int, int], _Path] = {}
        for row in rows:
            if not remaining:
                reasons.add("max_edges")
                break
            remaining -= 1
            step = steps[row.mapping_index]
            source = nodes[row.origin_uid]
            destinations = groups[step][row.origin_uid]
            if all((row.uid, dest) in visited for dest, _ in destinations):
                continue
            if depth == request.max_depth:
                reasons.add("max_depth")
                break
            if row.uid not in nodes:
                if len(nodes) == request.max_nodes:
                    reasons.add("max_nodes")
                    continue
                nodes[row.uid] = _Node.from_row(row)
            target = nodes[row.uid]
            hop = _hop(source, target, step, row)
            for dest, path in destinations:
                key = (target.uid, dest)
                if key in visited:
                    continue
                candidate = path + (hop,)
                if key not in following or _order(candidate) < _order(following[key]):
                    following[key] = candidate
                if (
                    not program[dest].accepts
                    or target.uid == root.uid
                    or (target_euid is not None and target.euid != target_euid)
                    or (
                        request.target_role is not None
                        and target.coordinates not in roles[request.target_role]
                    )
                ):
                    continue
                prior = answers.get(target.uid)
                if prior is None or (
                    not _direct(candidate, request.predicate),
                    _order(candidate),
                ) < (not _direct(prior, request.predicate), _order(prior)):
                    answers[target.uid] = candidate
        if "max_edges" in reasons or not following:
            break
        visited.update(following)
        frontier = following

    if len(answers) > request.max_results:
        reasons.add("max_results")
    complete = not reasons and visibility.coverage_complete
    meta = {
        "contract": "tapdb.semantics:v1",
        "scope": "owner_local_visible",
        "service_id": registry.service_id,
        "root_euid": root.euid,
        "root_revision": root.record_revision,
        "snapshot_at": root.snapshot_at.isoformat(),
        "rule_version": registry.version,
        "predicate": request.predicate,
        "target_role": request.target_role,
        "mode": request.mode,
        "complete": complete,
        "partial": not complete,
        "restricted": not visibility.coverage_complete,
        "truncated": bool(reasons),
        "truncation_reasons": sorted(reasons),
    }
    if not complete and request.mode == "strict":
        raise SemanticIncompleteError(meta)
    items = []
    for uid in sorted(answers)[: request.max_results]:
        node = nodes[uid]
        path = answers[uid]
        items.append(
            {
                "euid": node.euid,
                "euid_spec_version": node.spec,
                "record_revision": node.revision,
                "template": node.template,
                "kind": "direct" if _direct(path, request.predicate) else "inferred",
                "boundary": (
                    "external_reference" if node.coordinates in _XRF_COORDS else None
                ),
                "witness": [hop.row for hop in path],
            }
        )
    return {"meta": meta, "items": items}


def related(
    session: Session,
    request: SemanticQuery,
    *,
    registry: SemanticRegistry,
    tenant_scope: _Tenants,
    visibility: SemanticVisibility,
) -> dict:
    """Return distinct local answers and a deterministic witness per result."""
    with session.no_autoflush:
        return _evaluate(session, request, registry, tenant_scope, visibility, None)


def explain(
    session: Session,
    request: ExplainQuery,
    *,
    registry: SemanticRegistry,
    tenant_scope: _Tenants,
    visibility: SemanticVisibility,
) -> dict:
    """Explain one visible conclusion without exposing an independent target lookup."""
    with session.no_autoflush:
        return _evaluate(
            session, request, registry, tenant_scope, visibility, request.target_euid
        )
