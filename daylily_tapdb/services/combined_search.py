"""Local lineage search, with SQL predicates applied only to candidate endpoints.

Use the caller's scoped, read-only repeatable-read session. No model payloads,
authorization decisions or frontiers are retained between page requests.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)
from sqlalchemy import and_, func, literal, or_, select, union_all
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session, aliased, joinedload
from sqlalchemy.sql import ColumnElement

from daylily_tapdb.euid import binding_spec_version, exact_euid_key
from daylily_tapdb.external_references import (
    _canonical_xrf_filter,
    _project_outbound_external_references,
)
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage
from daylily_tapdb.services.object_search import _result_columns, _to_search_result
from daylily_tapdb.timing import timed


class StaleTraversalError(ValueError):
    """The visible traversal changed between pages. Restart at the root."""


def _exact(value: str) -> str:
    if not value.isprintable() or value.strip() != value:
        raise ValueError("expected exact, unpadded text")
    return value


Exact = Annotated[str, Field(min_length=1, max_length=128), AfterValidator(_exact)]


def _public_key(key: str) -> str:
    """One public properties key, never a SQL or JSON path."""
    name = key.casefold()
    if (
        not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,127}", key)
        or name
        in {
            "external_payload",
            "graph_data_path",
            "graph_presentation",
            "object_detail_path_template",
            "object_euid",
            "connection_string",
            "dsn",
            "headers",
        }
        or name.endswith(("_url", "_object_euid"))
        or re.search(
            r"auth|password|credential|secret|token|cookie|api[_-]?key|private[_-]?key",
            name,
        )
    ):
        raise ValueError("expected a public property key")
    return key


def _validate_json(value: JsonValue) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            _public_key(key)
            _validate_json(child)
    elif isinstance(value, list):
        for child in value:
            _validate_json(child)
    elif isinstance(value, str) and "\x00" in value:
        raise ValueError("JSON strings must not contain NUL")


class PropertyFilter(BaseModel):
    """A typed predicate under json_addl.properties, with explicit nested keys."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    key: Annotated[str, AfterValidator(_public_key)]
    path: list[Annotated[str, AfterValidator(_public_key)]] = Field(
        default_factory=list, max_length=12
    )
    op: Literal[
        "exists",
        "missing",
        "is_null",
        "eq",
        "gt",
        "gte",
        "lt",
        "lte",
        "contains",
        "text",
    ]
    value: JsonValue = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_operand(self):
        if self.op in {"exists", "missing", "is_null"}:
            if "value" in self.model_fields_set:
                raise ValueError("this operator takes no value")
            return self
        if "value" not in self.model_fields_set or self.value is None:
            raise ValueError("a value is required; use is_null for JSON null")
        if self.op in {"gt", "gte", "lt", "lte"} and type(self.value) not in (
            int,
            float,
        ):
            raise ValueError("range operators require a number")
        if self.op == "text" and (not isinstance(self.value, str) or not self.value):
            raise ValueError("text requires a nonempty string")
        if self.op == "contains" and not isinstance(self.value, (dict, list)):
            raise ValueError("contains requires a JSON object or array")
        if len(json.dumps(self.value, allow_nan=False)) > 4096:
            raise ValueError("property operand is too large")
        _validate_json(self.value)
        return self

    def predicate(self, model: Any = generic_instance) -> ColumnElement[bool]:
        """Compose on a mapped instance or SQLAlchemy alias. All input is bound."""
        properties = model.json_addl["properties"]
        field = properties[self.key]
        for segment in self.path:
            field = field[segment]
        if self.op == "missing":
            return field.is_(None)
        if self.op == "exists":
            return field.is_not(None)
        kind = func.jsonb_typeof(field)
        if self.op == "is_null":
            return kind == "null"
        if self.op == "text":
            return and_(
                kind == "string", field.astext.icontains(self.value, autoescape=True)
            )
        operand = literal(self.value, type_=JSONB)
        if self.op == "eq":
            return field == operand
        if self.op == "contains":
            return field.contains(operand)
        # Native JSONB numeric comparison avoids a cast on heterogeneous rows.
        compare = {
            "gt": field > operand,
            "gte": field >= operand,
            "lt": field < operand,
            "lte": field <= operand,
        }
        return and_(kind == "number", compare[self.op])


class CombinedSearchRequest(BaseModel):
    """Root and edge selectors control traversal. All other filters AND endpoints."""

    model_config = ConfigDict(extra="forbid", strict=True)

    root_euid: Annotated[str, Field(max_length=256), AfterValidator(exact_euid_key)]
    direction: Literal["parent_to_child", "child_to_parent", "both"]
    max_depth: int = Field(ge=0, le=8)
    include_root: bool = False
    project_references: bool = False
    max_nodes: int = Field(default=200, ge=1, le=1000)
    max_edges: int = Field(default=500, ge=1, le=5000)
    relationship_types: list[Exact] = Field(default_factory=list, max_length=32)
    category: Exact | None = None
    type: Exact | None = None
    subtype: Exact | None = None
    version: Exact | None = None
    bstatus: Exact | None = None
    filters: list[PropertyFilter] = Field(default_factory=list, max_length=32)
    limit: int = Field(default=50, ge=1, le=100)
    cursor: str | None = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def validate_depth(self):
        if self.max_depth == 0 and not self.include_root:
            raise ValueError("zero depth requires include_root")
        return self

    @field_validator("relationship_types")
    @classmethod
    def unique_relationships(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("relationship_types must be unique")
        return values

    def endpoint_predicate(self, model: Any = generic_instance) -> ColumnElement[bool]:
        """Compose trusted mapped columns, including aliases, with property filters."""
        clauses = [model.is_deleted.is_(False)]
        for name in ("category", "type", "subtype", "version", "bstatus"):
            value = getattr(self, name)
            if value is not None:
                clauses.append(getattr(model, name) == value)
        return and_(*clauses, *(f.predicate(model) for f in self.filters))


def _live(model: Any, root: Any, tenants: frozenset[str | None]):
    scoped = [tenant for tenant in tenants if tenant is not None]
    allowed = model.tenant_id.in_(scoped)
    if None in tenants:
        shared = model.tenant_id.is_(None)
        allowed = or_(allowed, shared) if scoped else shared
    return and_(
        model.is_deleted.is_(False),
        model.domain_code == root.domain_code,
        model.issuer_app_code == root.issuer_app_code,
        allowed,
    )


def _cursor_key(
    request: CombinedSearchRequest,
    service_name: str,
    root: Any,
    tenants: frozenset[str | None],
    principal: str | None,
) -> str:
    # A cursor identifies a query and position. It grants no read authority.
    material = [
        service_name,
        root.domain_code,
        root.issuer_app_code,
        root.uid,
        principal,
        sorted(t or "" for t in tenants),
        request.model_dump(exclude={"cursor", "limit"}),
    ]
    return _position_key(material)


def _position_key(material: list[Any]) -> str:
    digest = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _after(cursor: str | None, key: str, revision: str) -> int:
    if cursor is None:
        return 0
    match = re.fullmatch(
        r"v2\.([a-zA-Z0-9_-]{43})\.([a-f0-9]{64})\.([1-9][0-9]{0,18})", cursor
    )
    if not match or match[1] != key or int(match[3]) >= 2**63:
        raise ValueError("cursor is malformed or belongs to a different search")
    if match[2] != revision:
        raise StaleTraversalError("stale traversal cursor")
    return int(match[3])


def _expand(
    request: CombinedSearchRequest,
    root: Any,
    tenants: frozenset[str | None],
    frontier: list[int],
    visited: dict[int, int],
    limit: int,
):
    """One ordered adjacency scan per hop, scoped before the edge limit."""
    edge = generic_instance_lineage
    source = aliased(generic_instance, name="source")
    target = generic_instance
    parent, child = edge.parent_instance_uid, edge.child_instance_uid

    def step(origin, destination):
        # Both live endpoints must be visible. Excluding earlier frontiers
        # prevents cycles or backtracking from consuming the discovery budget.
        eligible = destination.not_in(visited.keys())
        if request.project_references and origin is parent:
            # Keep each distinct active assertion, even if two paths of unequal
            # length share an XRF. The reference is never a traversal frontier.
            eligible = or_(eligible, _canonical_xrf_filter(target))
        query = (
            select(
                edge.uid.label("edge_uid"),
                edge.record_revision.label("edge_revision"),
                target.uid,
                target.record_revision.label("node_revision"),
                target.category,
                target.type,
                edge.child_instance_uid.label("child_uid"),
            )
            .select_from(edge)
            .join(source, source.uid == origin)
            .join(target, target.uid == destination)
            .where(
                origin.in_(frontier),
                eligible,
                _live(edge, root, tenants),
                _live(source, root, tenants),
                _live(target, root, tenants),
            )
        )
        if request.relationship_types:
            query = query.where(edge.relationship_type.in_(request.relationship_types))
        return query

    # Separate indexed joins for each direction. Their rows are disjoint
    # because the source is visited and the destination is new.
    if request.direction == "both":
        query = union_all(step(parent, child), step(child, parent))
    elif request.direction == "parent_to_child":
        query = step(parent, child)
    else:
        query = step(child, parent)
    return query.order_by("edge_uid").limit(limit)


def _project_bridges(session: Session, depths: dict[int, int]) -> dict[str, Any]:
    """Project only outbound assertions selected by the scoped walk."""
    from daylily_tapdb.services.graph_payloads import _unsupported_reference_boundary

    result: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    evidence = {"assertions": result, "blocked_references": blocked}
    if not depths:
        return evidence
    edge = generic_instance_lineage
    rows = session.scalars(
        select(edge)
        .where(edge.uid.in_(depths.keys()))
        .options(
            joinedload(edge.parent_instance),
            joinedload(edge.child_instance).joinedload(
                generic_instance.parent_template
            ),
        )
        .order_by(edge.uid)
    )
    for lineage in rows:
        parent = lineage.parent_instance
        boundary = _unsupported_reference_boundary(lineage.child_instance)
        if boundary:
            blocked.append(
                {
                    "code": boundary["code"],
                    "lineage_euid": lineage.euid,
                    "lineage_euid_spec_version": binding_spec_version(
                        lineage.euid_spec_version
                    ),
                }
            )
            continue
        projection = _project_outbound_external_references(parent, lineages=[lineage])
        for assertion in projection["external_refs"]:
            result.append(
                {
                    "depth": depths[lineage.uid],
                    "source_euid": parent.euid,
                    "source_revision": parent.record_revision,
                    "lineage_revision": lineage.record_revision,
                    "external_reference_revision": lineage.child_instance.record_revision,
                    "source_euid_spec_version": binding_spec_version(
                        parent.euid_spec_version
                    ),
                    **assertion,
                }
            )
    return evidence


def _traverse(
    session: Session,
    request: CombinedSearchRequest,
    root: Any,
    tenants: frozenset[str | None],
) -> tuple[dict[int, int], dict[str, Any], str]:
    """BFS gives minimum hop distances even with cycles and convergent paths."""
    visited = {root.uid: 0}
    # Fingerprint the same ordered, scoped rows already needed by BFS. The
    # token describes this bounded view, never an entire database snapshot.
    revision = hashlib.sha256(f"{root.uid}:{root.record_revision}".encode())
    frontier = [root.uid]
    edges = 0
    reason = None
    assertions: dict[int, int] = {}
    boundaries = 0
    if root.category == "reference" and root.type == "external_identifier":
        frontier = []
        boundaries = 1
    for depth in range(1, request.max_depth + 2):
        if not frontier or reason:
            break
        # One extra row distinguishes an exact fit from an incomplete walk.
        room = request.max_edges - edges
        # A full node budget still permits more assertions to a visited
        # reference. A single lookahead could silently omit sibling assertions.
        if depth > request.max_depth or (
            len(visited) == request.max_nodes and not request.project_references
        ):
            room = 0
        rows = session.execute(
            _expand(request, root, tenants, frontier, visited, room + 1)
        )
        frontier = []
        for row in rows:
            if depth > request.max_depth:
                reason = "max_depth"
                break
            if edges == request.max_edges:
                reason = "max_edges"
                break
            edges += 1
            if row.uid not in visited and len(visited) == request.max_nodes:
                reason = "max_nodes"
                break
            revision.update(
                f"|{row.edge_uid}:{row.edge_revision}:{row.uid}:{row.node_revision}".encode()
            )
            if (
                request.project_references
                and row.uid == row.child_uid
                and row.category == "reference"
                and row.type == "external_identifier"
            ):
                assertions[row.edge_uid] = depth
            if row.uid in visited:
                continue
            visited[row.uid] = depth
            if row.category == "reference" and row.type == "external_identifier":
                # A local reference can match but never becomes a bridge.
                boundaries += 1
            else:
                frontier.append(row.uid)
    traversal = {
        "truncated": reason is not None,
        "reason": reason,
        "visited": len(visited),
        "edges": edges,
        "reference_boundaries": boundaries,
        **(
            _project_bridges(session, assertions)
            if request.project_references and request.cursor is None
            else {}
        ),
        "max_depth": request.max_depth,
        "max_nodes": request.max_nodes,
        "max_edges": request.max_edges,
    }
    revision.update(f"|{reason}".encode())
    return visited, traversal, revision.hexdigest()


@timed("search.combined")
def search_combined(
    session: Session,
    *,
    request: CombinedSearchRequest,
    service_name: str,
    tenant_scope: frozenset[str | None] | None = None,
    principal: str | None = None,
) -> dict[str, Any]:
    """Search live descendants/ancestors in the caller's existing RLS session.

    tenant_scope is trusted service configuration only. With no configured
    mixed scope, all edges and endpoints must have the root's exact tenant.
    The root counts toward max_nodes and matches only with include_root. A new page repeats
    traversal under the caller's current privileges, then seeks by instance UID.
    """
    node = generic_instance
    with session.no_autoflush:
        root = session.execute(
            select(
                node.uid,
                node.record_revision,
                node.euid_spec_version,
                node.domain_code,
                node.issuer_app_code,
                node.tenant_id,
                node.category,
                node.type,
            ).where(node.euid == request.root_euid, node.is_deleted.is_(False))
        ).one_or_none()
        if root is None:
            raise LookupError("search root not found")
        tenant = str(root.tenant_id) if root.tenant_id is not None else None
        if tenant_scope is None:
            tenant_scope = frozenset({tenant})
        if (
            tenant not in tenant_scope
            or not root.domain_code
            or not root.issuer_app_code
        ):
            raise LookupError("search root not found")
        key = _cursor_key(request, service_name, root, tenant_scope, principal)
        visited, traversal, revision = _traverse(session, request, root, tenant_scope)
        after = _after(request.cursor, key, revision)
        if not request.include_root:
            del visited[root.uid]
        rows = []
        if visited:
            rows = session.execute(
                select(*_result_columns(node), node.record_revision)
                .where(
                    _live(node, root, tenant_scope),
                    node.uid.in_(visited.keys()),
                    node.uid > after,
                    request.endpoint_predicate(node),
                )
                .order_by(node.uid)
                .limit(request.limit + 1)
            ).all()
    items = [
        {
            **_to_search_result(row, record_type="instance", service_name=service_name),
            "record_revision": row.record_revision,
            "depth": visited[row.uid],
        }
        for row in rows[: request.limit]
    ]
    return {
        "meta": {
            "contract": "dag:combined:v1",
            "service_id": service_name,
            "root_euid": request.root_euid,
            "root_euid_spec_version": binding_spec_version(root.euid_spec_version),
            "root_tenant_id": tenant,
            "root_revision": root.record_revision,
            "owner_revision": revision,
        },
        "items": items,
        "page": {
            "limit": request.limit,
            "returned": len(items),
            "next_cursor": (
                f"v2.{key}.{revision}.{items[-1]['uid']}"
                if len(rows) > request.limit
                else None
            ),
        },
        "traversal": traversal,
    }
