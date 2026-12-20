"""Reusable DAG payload builders."""

from __future__ import annotations

import hashlib
import json
from collections import deque
from datetime import datetime, timezone
from graphlib import CycleError, TopologicalSorter
from heapq import merge
from itertools import islice
from typing import Any, Literal

from sqlalchemy import BigInteger, all_, cast, column, func, or_, select, true, tuple_
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import contains_eager, joinedload, load_only, selectinload

from daylily_tapdb.euid import binding_spec_version
from daylily_tapdb.external_references import (
    OPAQUE_IDENTIFIER_TEMPLATE_CODE,
    TAPDB_OBJECT_TEMPLATE_CODE,
    ExternalReferenceContractError,
    _canonical_xrf_filter,
    _is_xrf_coordinates,
    _project_outbound_external_references,
    _require_assertion_provenance,
    _target_from_reference,
)
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage
from daylily_tapdb.services.graph_errors import (
    add_issue,
    prune_stopped_branches,
    relationship_error,
    retain_acyclic_edges,
    stop_node,
)
from daylily_tapdb.timing import phase, timed


def _isoformat_attr(obj: Any, attr: str) -> str | None:
    value = getattr(obj, attr, None)
    return value.isoformat() if value is not None else None


class DagV2GraphContractError(ValueError):
    """Raised when persisted lineage cannot be represented as a safe DAG v2."""


def _unsupported_reference_boundary(obj: Any) -> dict[str, str] | None:
    """Recognize a typed reference family without interpreting its old payload."""
    coordinates = tuple(
        str(getattr(obj, field, "") or "")
        for field in (
            "category",
            "type",
            "subtype",
            "version",
        )
    )
    if _is_xrf_coordinates(obj):
        return None
    for code in (TAPDB_OBJECT_TEMPLATE_CODE, OPAQUE_IDENTIFIER_TEMPLATE_CODE):
        current = tuple(code.rstrip("/").split("/"))
        if coordinates[:3] == current[:3] and coordinates[3] != current[3]:
            return {
                "code": "unsupported_external_reference",
                "status": "not_traversed",
                "reference_version": coordinates[3],
                "supported_version": current[3],
                "message": (
                    f"External reference version {coordinates[3]} is unsupported; "
                    f"not traversed. Canonical version {current[3]} is required."
                ),
            }
    return None


def _boundary_warnings(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "service_id": node["data"]["service_id"],
            "euid": node["data"]["euid"],
            **node["data"]["traversal_boundary"],
        }
        for node in nodes
        if node["data"].get("traversal_boundary")
    ] + [
        {
            "service_id": node["data"]["service_id"],
            "euid": node["data"]["euid"],
            **issue,
        }
        for node in nodes
        for issue in node["data"].get("graph_issues", [])
    ]


def _boundary_meta(nodes: list[dict[str, Any]]) -> dict[str, Any]:
    codes = [
        n["data"]["traversal_boundary"]["code"]
        for n in nodes
        if n["data"].get("traversal_boundary")
    ]
    issues = sum(len(n["data"].get("graph_issues", [])) for n in nodes)
    return {
        "partial": bool(codes or issues),
        "unsupported_external_references": codes.count(
            "unsupported_external_reference"
        ),
        "node_errors": sum(code != "unsupported_external_reference" for code in codes),
        "blocked_relationships": issues,
    }


class GraphLineageReader:
    """Request-local adjacency batches through the caller's scoped ORM session.

    Endpoint identity and scope are loaded under the same RLS context. Large
    properties are loaded only for the retained graph and its typed references.
    No graph or authorization data survives the request.
    """

    batch_size = 128

    def __init__(
        self,
        session: Any,
        *,
        endpoint_strategy: Literal["joined", "selectin"] = "joined",
        reuse_edges: bool = False,
    ):
        # These experiments are independent. Select-in spends additional
        # round trips to fetch distinct endpoint keys per relationship.
        # Reverse-edge reuse is valid only inside this one scoped snapshot.
        if endpoint_strategy not in ("joined", "selectin"):
            raise ValueError("endpoint_strategy must be joined or selectin")
        if type(reuse_edges) is not bool:
            raise ValueError("reuse_edges must be a boolean")
        self.session = session
        self.endpoint_strategy = endpoint_strategy
        self.reuse_edges = reuse_edges
        self._reverse: dict[int, dict[int, Any]] = {}
        self.page_rows = 0
        self.reused_rows = 0
        self.reference_rows = 0
        self.reference_parents = 0
        self.outgoing: dict[int, list[Any]] = {}
        self._pending: dict[int, list[Any]] = {}
        self._more: set[int] = set()
        self._without_xrf: set[int] = set()
        self._retained: frozenset[int] | None = None

    def restrict_to(self, objects: list[Any]) -> None:
        """Once full, future pages need only edges between admitted nodes."""
        if self._retained is None:
            self._retained = frozenset(int(obj.uid) for obj in objects)

    @timed("graph.page")
    def _page(
        self, uids: list[int], cursor: tuple[str, int] | None = None
    ) -> list[Any]:
        model = generic_instance_lineage
        endpoint = generic_instance
        endpoint_fields = [
            endpoint.uid,
            endpoint.euid,
            endpoint.euid_spec_version,
            endpoint.domain_code,
            endpoint.issuer_app_code,
            endpoint.tenant_id,
            endpoint.is_deleted,
            endpoint.category,
            endpoint.type,
            endpoint.subtype,
            endpoint.version,
        ]
        key = model.euid.collate("C")
        active = [model.is_deleted.is_(False)]
        if self._retained is not None:
            active.extend(
                [
                    model.parent_instance_uid.in_(self._retained),
                    model.child_instance_uid.in_(self._retained),
                ]
            )
        if self._reverse:
            # The other end of each retained edge has already been read in
            # this snapshot. Exclude it before LIMIT, then merge it back at
            # the same key below. Reuse never consumes a database page slot.
            seen = [key for uid in uids for key in self._reverse.get(uid, {})]
            if seen:
                active.append(model.uid != all_(cast(seen, ARRAY(BigInteger))))
        query = self.session.query(model)
        if len(uids) == 1:
            query = query.filter(
                *active,
                or_(
                    model.parent_instance_uid == uids[0],
                    model.child_instance_uid == uids[0],
                ),
            )
            if cursor is not None:
                query = query.filter(tuple_(key, model.uid) > cursor)
            query = query.order_by(key, model.uid).limit(self.batch_size + 1)
        else:
            # A shared LIMIT says nothing about which endpoints have more edges.
            # Each endpoint gets its own ordered page and one lookahead row.
            # One typed bind keeps the statement cacheable across window sizes.
            roots = (
                func.unnest(cast(uids, ARRAY(BigInteger)))
                .table_valued(column("root_uid", BigInteger))
                .render_derived(name="roots")
            )
            first = (
                select(model.uid)
                .where(
                    *active,
                    or_(
                        model.parent_instance_uid == roots.c.root_uid,
                        model.child_instance_uid == roots.c.root_uid,
                    ),
                )
                .order_by(key, model.uid)
                .limit(self.batch_size + 1)
                .correlate(roots)
                .lateral("first_edges")
            )
            ids = select(first.c.uid).select_from(roots.join(first, true()))
            query = query.filter(model.uid.in_(ids)).order_by(key, model.uid)
        loader = joinedload if self.endpoint_strategy == "joined" else selectinload
        rows = list(
            query.options(
                load_only(
                    model.uid,
                    model.euid,
                    model.euid_spec_version,
                    model.parent_instance_uid,
                    model.child_instance_uid,
                    model.domain_code,
                    model.issuer_app_code,
                    model.tenant_id,
                    model.is_deleted,
                ),
                loader(model.parent_instance).load_only(*endpoint_fields),
                loader(model.child_instance).load_only(*endpoint_fields),
            ).all()
        )

        self.page_rows += len(rows)
        return rows

    def retain_reverse(self, uid: int, row: Any) -> None:
        # Never overlay edges onto a page that was fetched earlier in the
        # same prefetch window. Its SQL cursor did not exclude those keys.
        if uid not in self._pending:
            self._reverse.setdefault(uid, {})[int(row.uid)] = row

    @timed("graph.prefetch")
    def prefetch(self, current: Any, queue: deque[tuple[Any, int]]) -> None:
        # Fetch one complete window. Sliding it by one on every visit turns
        # the entire tail after the first page into single-node queries.
        uid = int(current.uid)
        if uid in self._pending:
            return
        pending = [uid]
        pending.extend(
            int(item.uid)
            for item, _ in islice(queue, self.batch_size - 1)
            if not _unsupported_reference_boundary(item)
            and int(item.uid) not in self._pending
        )
        for offset in range(0, len(pending), self.batch_size):
            uids = pending[offset : offset + self.batch_size]
            page = self._page(uids)
            for uid in uids:
                self._pending[uid] = []
            selected = set(uids)
            for edge in page:
                for uid in selected.intersection(
                    (edge.parent_instance_uid, edge.child_instance_uid)
                ):
                    if len(self._pending[uid]) < self.batch_size:
                        self._pending[uid].append(edge)
                    else:
                        self._more.add(uid)

    def _fresh_rows(self, uid: int):
        page = self._pending.pop(uid)
        more = uid in self._more
        self._more.discard(uid)
        while True:
            yield from page
            if not more:
                return
            cursor = (page[-1].euid, page[-1].uid)
            page = self._page([uid], cursor)
            more = len(page) > self.batch_size
            page = page[: self.batch_size]

    def neighbors(self, uid: int):
        rows = self._fresh_rows(uid)
        cached = self._reverse.get(uid)
        if cached:
            # EUIDs sort in PostgreSQL C order. A cached edge goes through
            # the same scope, truncation and reference checks at both ends.
            def sort_key(edge):
                return edge.euid, edge.uid

            rows = merge(rows, sorted(cached.values(), key=sort_key), key=sort_key)
        has_xrf = False
        for row in rows:
            if cached and row.uid in cached:
                self.reused_rows += 1
            outbound = row.parent_instance_uid == uid
            neighbor = row.child_instance if outbound else row.parent_instance
            yield row, neighbor
            if outbound and neighbor is not None and neighbor.category == "reference":
                has_xrf |= _is_xrf_coordinates(neighbor)
        if cached:
            del self._reverse[uid]
        # Only full, unrestricted iteration proves absence of typed
        # assertions. A caller breaking early never resumes this branch.
        if self._retained is None and not has_xrf:
            self._without_xrf.add(uid)

    def load_references(self, nodes: list[Any]) -> None:
        """Batch typed outbound assertions in the retained RLS snapshot."""
        # A boundary node can still have external references. Load exactly
        # those typed assertions even if traversal stopped on the first page.
        parents = [
            int(node.uid)
            for node in nodes
            if int(node.uid) not in self._without_xrf
            and not _unsupported_reference_boundary(node)
        ]
        self.outgoing = {int(node.uid): [] for node in nodes}
        edge_model = generic_instance_lineage
        self.reference_parents = len(parents)
        with phase("graph.references", batch_size=len(parents)):
            for offset in range(0, len(parents), self.batch_size):
                references = (
                    self.session.query(edge_model)
                    .join(edge_model.child_instance)
                    .filter(
                        edge_model.parent_instance_uid.in_(
                            parents[offset : offset + self.batch_size]
                        ),
                        edge_model.is_deleted.is_(False),
                        _canonical_xrf_filter(generic_instance),
                        generic_instance.is_deleted.is_(False),
                    )
                    .options(
                        contains_eager(edge_model.child_instance).joinedload(
                            generic_instance.parent_template
                        )
                    )
                    .order_by(edge_model.euid, edge_model.uid)
                    .yield_per(self.batch_size)
                )
                for edge in references:
                    self.reference_rows += 1
                    self.outgoing[int(edge.parent_instance_uid)].append(edge)

    @timed("graph.materialize")
    def materialize(self, nodes: list[Any], edges: list[Any]) -> None:
        """Hydrate retained payloads without decoding every boundary neighbor.

        Outbound typed references remain part of each node's native contract,
        including those beyond the requested traversal depth. Their canonical
        templates and assertion payloads must therefore also be materialized.
        Every batch uses the caller's RLS session and fails on missing rows.
        """
        selected_nodes = {int(node.uid): node for node in nodes}
        selected_edges = {int(edge.uid): edge for edge in edges}
        self.load_references(nodes)
        edge_model = generic_instance_lineage
        for outgoing in self.outgoing.values():
            for edge in outgoing:
                # The scoped join hydrated both records, including boundary XRFS.
                selected_nodes.pop(int(edge.child_instance_uid), None)
                selected_edges.pop(int(edge.uid), None)
        # An XRF can also be the root with no retained incoming assertion.
        standalone = {
            uid: node
            for uid, node in selected_nodes.items()
            if _is_xrf_coordinates(node)
        }
        for uid in standalone:
            del selected_nodes[uid]
        node = generic_instance
        # Identity, endpoints and scope were fetched by the adjacency reader.
        # Only typed references need their full authoritative template.
        with phase("graph.hydrate"):
            for model, selected, projection in (
                (node, standalone, joinedload(node.parent_template)),
                (
                    node,
                    selected_nodes,
                    load_only(
                        node.uid,
                        node.record_revision,
                        node.json_addl,
                        node.name,
                        node.created_dt,
                        node.modified_dt,
                    ),
                ),
                (
                    edge_model,
                    selected_edges,
                    load_only(
                        edge_model.uid,
                        edge_model.record_revision,
                        edge_model.json_addl,
                        edge_model.created_dt,
                        edge_model.relationship_type,
                    ),
                ),
            ):
                uids = sorted(selected)
                for offset in range(0, len(uids), self.batch_size):
                    batch = uids[offset : offset + self.batch_size]
                    query = self.session.query(model).filter(
                        model.uid.in_(batch), model.is_deleted.is_(False)
                    )
                    rows = query.options(projection).all()
                    if {int(row.uid) for row in rows} != set(batch):
                        raise DagV2GraphContractError(
                            "Graph payload rows changed or became inaccessible during projection"
                        )


def _dict_attr(obj: Any, attr: str) -> dict[str, Any]:
    value = getattr(obj, attr, None)
    return dict(value) if isinstance(value, dict) else {}


def _properties(obj: Any) -> dict[str, Any]:
    value = _dict_attr(obj, "json_addl").get("properties")
    return dict(value) if isinstance(value, dict) else {}


def _active_related(value: Any) -> list[Any]:
    if value is None:
        return []
    query = value.filter_by(is_deleted=False) if hasattr(value, "filter_by") else value
    rows = query.all() if hasattr(query, "all") else list(query)
    return sorted(
        (row for row in rows if not bool(getattr(row, "is_deleted", False))),
        key=lambda row: str(getattr(row, "euid", "") or ""),
    )


def _clean_public_properties(obj: Any) -> dict[str, Any]:
    properties = _properties(obj)
    public: dict[str, Any] = {}
    for key, value in properties.items():
        if not isinstance(key, str):
            continue
        normalized_key = key.casefold()
        if normalized_key in {
            "external_payload",
            "base_url",
            "auth",
            "auth_mode",
            "graph_data_path",
            "graph_presentation",
            "object_detail_path_template",
        }:
            continue
        if normalized_key.startswith("auth_") or normalized_key.endswith("_url"):
            continue
        public[key] = value
    return public


def _v2_node_presentation(obj: Any) -> dict[str, Any]:
    raw = _properties(obj).get("graph_presentation")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise DagV2GraphContractError("graph_presentation must be an object")
    presentation: dict[str, Any] = {}
    if "role" in raw:
        role = str(raw["role"] or "")
        if role != role.strip() or not role or len(role) > 64:
            raise DagV2GraphContractError(
                "graph_presentation.role must be exact and 1-64 characters"
            )
        presentation["role"] = role
    if "collapse_by_default" in raw:
        if not isinstance(raw["collapse_by_default"], bool):
            raise DagV2GraphContractError(
                "graph_presentation.collapse_by_default must be boolean"
            )
        presentation["collapse_by_default"] = raw["collapse_by_default"]
    if "expected_fanout" in raw:
        fanout = raw["expected_fanout"]
        if not isinstance(fanout, dict):
            raise DagV2GraphContractError(
                "graph_presentation.expected_fanout must be an object"
            )
        relationship_types = fanout.get("relationship_types")
        max_degree = fanout.get("max_degree")
        reason = str(fanout.get("reason") or "")
        if (
            not isinstance(relationship_types, list)
            or not relationship_types
            or any(
                not isinstance(item, str) or not item or item != item.strip()
                for item in relationship_types
            )
        ):
            raise DagV2GraphContractError(
                "expected_fanout.relationship_types must be a non-empty string list"
            )
        if (
            not isinstance(max_degree, int)
            or isinstance(max_degree, bool)
            or max_degree < 1
        ):
            raise DagV2GraphContractError(
                "expected_fanout.max_degree must be a positive integer"
            )
        if reason != reason.strip() or not reason or len(reason) > 512:
            raise DagV2GraphContractError(
                "expected_fanout.reason must be exact and 1-512 characters"
            )
        presentation["expected_fanout"] = {
            "relationship_types": sorted(set(relationship_types)),
            "max_degree": max_degree,
            "reason": reason,
        }
    unsupported = set(raw) - {"role", "collapse_by_default", "expected_fanout"}
    if unsupported:
        raise DagV2GraphContractError(
            "Unsupported graph_presentation field(s): " + ", ".join(sorted(unsupported))
        )
    return presentation


def _v2_node(
    obj: Any,
    *,
    record_type: str,
    service_id: str,
    outbound_lineages: list[Any] | None = None,
    include_revisions: bool = False,
    tenant_scope: frozenset[str | None] | None = None,
) -> dict[str, Any]:
    boundary = (
        _unsupported_reference_boundary(obj) if record_type == "instance" else None
    )
    euid = getattr(obj, "euid", None)
    data: dict[str, Any] = {
        "id": euid,
        "euid": euid,
        "euid_spec_version": binding_spec_version(obj.euid_spec_version),
        "display_label": getattr(obj, "name", None) or euid,
        "service_id": service_id,
        "record_type": record_type,
        "category": getattr(obj, "category", None),
        "type": getattr(obj, "type", None),
        "subtype": getattr(obj, "subtype", None),
        "version": getattr(obj, "version", None),
        "tenant_id": str(getattr(obj, "tenant_id", "") or "") or None,
        "created_dt": _isoformat_attr(obj, "created_dt"),
        "modified_dt": _isoformat_attr(obj, "modified_dt"),
        "properties": {},
        "presentation": {},
        "external_refs": [],
        "external_identifiers": [],
    }
    if boundary:
        data["traversal_boundary"] = boundary
        data["expandable"] = False
        return {"data": data}
    # Only documented, attributable data errors become a boundary. Database,
    # authorization and programming failures are not caught here.
    raw = getattr(obj, "json_addl", None)
    if not isinstance(raw, dict) or (
        ("properties" in raw or record_type == "lineage")
        and not isinstance(raw.get("properties"), dict)
    ):
        return {"data": stop_node(data, "invalid_node_contract")}
    try:
        if record_type == "instance" and _is_xrf_coordinates(obj):
            _target_from_reference(obj)
        _project_outbound_external_references(obj, lineages=[])
    except ExternalReferenceContractError:
        return {"data": stop_node(data, "invalid_external_reference")}
    try:
        data["presentation"] = _v2_node_presentation(obj)
    except DagV2GraphContractError:
        return {"data": stop_node(data, "invalid_node_presentation")}
    data["properties"] = _clean_public_properties(obj)
    lineages = (
        outbound_lineages
        if outbound_lineages is not None
        else _active_related(getattr(obj, "parent_of_lineages", None))
    )
    for lineage in lineages:
        reference = getattr(lineage, "child_instance", None)
        if reference is None or not _is_xrf_coordinates(reference):
            continue
        try:
            # Boundary projections can include an assertion outside the
            # retained neighborhood. Apply the same endpoint scope here.
            _validate_lineage_scope(obj, lineage, reference, tenant_scope)
            # A malformed reference is isolated at its own node; it must not
            # suppress the source's other canonical reference assertions.
            # The authoritative projection validates the target itself.
            external = _project_outbound_external_references(obj, lineages=[lineage])
        except (ExternalReferenceContractError, DagV2GraphContractError):
            add_issue(data, relationship_error("invalid_relationship", lineage.euid))
            continue
        if include_revisions:
            for item in external["external_refs"] + external["external_identifiers"]:
                item.update(
                    source_revision=obj.record_revision,
                    external_reference_revision=reference.record_revision,
                    lineage_revision=lineage.record_revision,
                )
        data["external_refs"].extend(external["external_refs"])
        data["external_identifiers"].extend(external["external_identifiers"])
    return {"data": data}


def build_object_detail_v2_payload(
    obj: Any,
    *,
    record_type: str,
    service_id: str,
    outbound_lineages: list[Any] | None = None,
) -> dict[str, Any]:
    """Return safe v2 object detail without legacy routing metadata."""

    return dict(
        _v2_node(
            obj,
            record_type=record_type,
            service_id=service_id,
            outbound_lineages=outbound_lineages,
        )["data"]
    )


def _scope_tuple(obj: Any) -> tuple[str, str, str | None]:
    tenant = str(getattr(obj, "tenant_id", "") or "") or None
    return (
        str(getattr(obj, "domain_code", "") or ""),
        str(getattr(obj, "issuer_app_code", "") or ""),
        tenant,
    )


def _validate_lineage_scope(
    root: Any,
    lineage: Any,
    neighbor: Any,
    tenant_scope: frozenset[str | None] | None = None,
) -> None:
    root_domain, root_owner, root_tenant = _scope_tuple(root)
    neighbor_domain, neighbor_owner, neighbor_tenant = _scope_tuple(neighbor)
    lineage_domain, lineage_owner, lineage_tenant = _scope_tuple(lineage)
    if not root_domain or not root_owner:
        raise DagV2GraphContractError("DAG v2 root is missing domain/owner scope")
    if (neighbor_domain, neighbor_owner) != (root_domain, root_owner):
        raise DagV2GraphContractError(
            "Cross-domain or cross-owner lineage is forbidden"
        )
    if (lineage_domain, lineage_owner) != (root_domain, root_owner):
        raise DagV2GraphContractError("Lineage row scope differs from its endpoints")
    if tenant_scope is not None:
        if not {root_tenant, neighbor_tenant, lineage_tenant}.issubset(tenant_scope):
            raise DagV2GraphContractError(
                "Lineage lies outside the configured service tenant scope"
            )
        return
    if neighbor_tenant == root_tenant and lineage_tenant == root_tenant:
        return
    properties = _properties(lineage)
    if (
        bool(properties.get("approved_global_link"))
        and neighbor_tenant is None
        and lineage_tenant == root_tenant
        and _is_xrf_coordinates(neighbor)
    ):
        try:
            _target_from_reference(neighbor)
        except ExternalReferenceContractError as exc:
            raise DagV2GraphContractError(str(exc)) from exc
        return
    raise DagV2GraphContractError(
        "Cross-tenant lineage is forbidden unless it is an approved typed global link"
    )


def _v2_edge(lineage: Any, *, service_id: str) -> dict[str, Any]:
    lineage_euid = getattr(lineage, "euid", None)
    if not isinstance(lineage_euid, str) or not lineage_euid:
        raise DagV2GraphContractError("Lineage must have a persisted EUID")
    parent = getattr(lineage, "parent_instance", None)
    child = getattr(lineage, "child_instance", None)
    if parent is None or child is None:
        raise DagV2GraphContractError("Lineage endpoint could not be resolved")
    parent_euid = str(getattr(parent, "euid", "") or "")
    child_euid = str(getattr(child, "euid", "") or "")
    if not parent_euid or not child_euid:
        raise DagV2GraphContractError("Lineage endpoints must have persisted EUIDs")
    if parent_euid == child_euid or getattr(parent, "uid", None) == getattr(
        child, "uid", None
    ):
        raise DagV2GraphContractError("Self-loop lineage is forbidden")
    properties = _properties(lineage)
    asserted_at = properties.get("asserted_at") or _isoformat_attr(
        lineage, "created_dt"
    )
    provenance = properties.get("assertion_provenance")
    if provenance is None:
        lineage_euid = str(getattr(lineage, "euid", "") or "")
        if not lineage_euid:
            raise DagV2GraphContractError(
                "Lineage must have a persisted EUID for authoritative provenance"
            )
        provenance = f"tapdb.lineage:{lineage_euid}"
    else:
        try:
            provenance = _require_assertion_provenance(provenance)
        except ExternalReferenceContractError as exc:
            raise DagV2GraphContractError(str(exc)) from exc
    return {
        "data": {
            "id": getattr(lineage, "euid", None),
            "euid": getattr(lineage, "euid", None),
            "euid_spec_version": binding_spec_version(lineage.euid_spec_version),
            "source": parent_euid,
            "target": child_euid,
            "service_id": service_id,
            "relationship_type": getattr(lineage, "relationship_type", None),
            "presentation": {
                "semantics": getattr(lineage, "relationship_type", None),
                "asserted_at": asserted_at,
                "assertion_provenance": provenance,
                "evidence_refs": properties.get("evidence_refs") or [],
            },
        }
    }


def _assert_acyclic(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
    node_ids = {str(node["data"]["id"]) for node in nodes}
    graph: TopologicalSorter[str] = TopologicalSorter()
    for edge in edges:
        source = str(edge["data"]["source"])
        target = str(edge["data"]["target"])
        if source in node_ids and target in node_ids:
            graph.add(target, source)
    try:
        graph.prepare()
    except CycleError as exc:
        raise DagV2GraphContractError("Cycle detected in persisted lineage") from exc


@timed("graph.edges")
def _project_graph_edges(nodes, lineages, service_id):
    by_id = {node["data"]["euid"]: node["data"] for node in nodes}
    edges = []
    for lineage in sorted(lineages, key=lambda row: str(row.euid)):
        parent, child = (
            getattr(lineage, "parent_instance", None),
            getattr(lineage, "child_instance", None),
        )
        source = by_id.get(str(getattr(parent, "euid", "") or ""))
        target = by_id.get(str(getattr(child, "euid", "") or ""))
        if parent is None or child is None:
            visible = source if source is not None else target
            if visible is not None:
                add_issue(
                    visible, relationship_error("unavailable_endpoint", lineage.euid)
                )
            continue
        if source is None or target is None or source.get("traversal_boundary"):
            continue
        # A valid local edge may still display an invalid reference as a leaf.
        if not target.get("traversal_boundary") and any(
            issue.get("lineage_euid") == str(lineage.euid)
            and issue["code"] == "invalid_relationship"
            for issue in source.get("graph_issues", [])
        ):
            continue
        try:
            edges.append(_v2_edge(lineage, service_id=service_id))
        except DagV2GraphContractError:
            add_issue(source, relationship_error("invalid_relationship", lineage.euid))
    return edges


@timed("graph.revision")
def _graph_revision(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> str:
    with phase("graph.encode"):
        data = json.dumps(
            {"nodes": nodes, "edges": edges},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    with phase("graph.hash"):
        return hashlib.sha256(data).hexdigest()


@timed("graph.build")
def build_graph_v2_payload(
    obj: Any,
    *,
    record_type: str,
    service_id: str,
    depth: int,
    max_nodes: int,
    max_edges: int | None = None,
    snapshot_at: datetime | None = None,
    tenant_scope: frozenset[str | None] | None = None,
    lineage_reader: GraphLineageReader | None = None,
    include_revisions: bool = False,
) -> dict[str, Any]:
    """Build one bounded, validated, lineage-only DAG v2 snapshot."""

    if not isinstance(depth, int) or isinstance(depth, bool) or depth < 0:
        raise ValueError("depth must be a non-negative integer")
    if not isinstance(max_nodes, int) or isinstance(max_nodes, bool) or max_nodes < 1:
        raise ValueError("max_nodes must be a positive integer")
    if max_edges is not None and (
        not isinstance(max_edges, int) or isinstance(max_edges, bool) or max_edges < 1
    ):
        raise ValueError("max_edges must be a positive integer or None")
    snapshot = snapshot_at or datetime.now(timezone.utc)
    if snapshot.tzinfo is None:
        raise ValueError("snapshot_at must include a timezone")

    if record_type != "instance":
        nodes = [_v2_node(obj, record_type=record_type, service_id=service_id)]
        edges: list[dict[str, Any]] = []
        truncated = False
        truncation_reason = None
    else:
        nodes = []
        edges = []
        root_scope = _scope_tuple(obj)
        queue: deque[tuple[Any, int]] = deque([(obj, 0)])
        queued = {str(getattr(obj, "euid", "") or "")}
        visited: dict[str, Any] = {}
        included_edges: dict[str, Any] = {}
        traversal_issues: dict[str, list[dict[str, str]]] = {}
        truncated = False
        reasons: set[str] = set()
        while queue:
            current, current_depth = queue.popleft()
            current_euid = str(getattr(current, "euid", "") or "")
            queued.discard(current_euid)
            if not current_euid or current_euid in visited:
                continue
            if len(visited) >= max_nodes:
                truncated = True
                reasons.add("max_nodes")
                continue
            if _scope_tuple(current)[:2] != root_scope[:2]:
                raise DagV2GraphContractError(
                    "Cross-domain or cross-owner graph node is forbidden"
                )
            visited[current_euid] = current
            # Retain this exact persisted record as a visible leaf. Never read
            # its old target fields or use it to reach another local/remote node.
            if _unsupported_reference_boundary(current):
                continue
            if lineage_reader is not None:
                lineage_reader.prefetch(current, queue)
                relations = lineage_reader.neighbors(int(current.uid))
            else:
                outgoing = _active_related(getattr(current, "parent_of_lineages", None))
                incoming = _active_related(getattr(current, "child_of_lineages", None))
                relations = sorted(
                    [(row, getattr(row, "child_instance", None)) for row in outgoing]
                    + [
                        (row, getattr(row, "parent_instance", None)) for row in incoming
                    ],
                    key=lambda pair: str(getattr(pair[0], "euid", "") or ""),
                )
            for lineage, neighbor in relations:
                if neighbor is None:
                    # Do not expose the identity of an inaccessible endpoint.
                    traversal_issues.setdefault(current_euid, []).append(
                        relationship_error("unavailable_endpoint", lineage.euid)
                    )
                    continue
                if bool(getattr(neighbor, "is_deleted", False)):
                    continue
                _validate_lineage_scope(obj, lineage, neighbor, tenant_scope)
                if _unsupported_reference_boundary(lineage.parent_instance):
                    continue
                if current_depth >= depth:
                    neighbor_euid = str(getattr(neighbor, "euid", "") or "")
                    if neighbor_euid not in visited:
                        truncated = True
                        reasons.add("max_depth")
                        break
                    continue
                neighbor_euid = str(getattr(neighbor, "euid", "") or "")
                if (
                    neighbor_euid not in visited
                    and neighbor_euid not in queued
                    and len(visited) + len(queue) >= max_nodes
                ):
                    truncated = True
                    reasons.add("max_nodes")
                    if lineage_reader is not None and lineage_reader._retained is None:
                        lineage_reader.restrict_to(
                            [*visited.values(), *(item for item, _ in queue)]
                        )
                    continue
                edge_euid = str(getattr(lineage, "euid", "") or "")
                if not edge_euid:
                    traversal_issues.setdefault(current_euid, []).append(
                        relationship_error("invalid_relationship")
                    )
                    continue
                if (
                    edge_euid
                    and edge_euid not in included_edges
                    and max_edges is not None
                    and len(included_edges) >= max_edges
                ):
                    truncated = True
                    reasons.add("max_edges")
                    break
                if edge_euid:
                    included_edges[edge_euid] = lineage
                    if (
                        lineage_reader is not None
                        and lineage_reader.reuse_edges
                        and neighbor_euid not in visited
                    ):
                        lineage_reader.retain_reverse(int(neighbor.uid), lineage)
                if neighbor_euid not in visited and neighbor_euid not in queued:
                    queue.append((neighbor, current_depth + 1))
                    queued.add(neighbor_euid)
        if lineage_reader is not None:
            lineage_reader.materialize(
                list(visited.values()), list(included_edges.values())
            )
        with phase("graph.nodes"):
            nodes = [
                _v2_node(
                    node,
                    record_type="instance",
                    service_id=service_id,
                    include_revisions=include_revisions,
                    tenant_scope=tenant_scope,
                    outbound_lineages=(
                        lineage_reader.outgoing.get(int(node.uid), [])
                        if lineage_reader is not None
                        else None
                    ),
                )
                for _euid, node in sorted(visited.items())
            ]
        by_id = {node["data"]["euid"]: node["data"] for node in nodes}
        for euid, issues in traversal_issues.items():
            for issue in issues:
                add_issue(by_id[euid], issue)
        edges = _project_graph_edges(nodes, list(included_edges.values()), service_id)
        nodes, edges = prune_stopped_branches(nodes, edges, str(obj.euid))
        edges = retain_acyclic_edges(nodes, edges)
        truncation_reason = "+".join(sorted(reasons)) if reasons else None

    if include_revisions:
        # Explicit readers can carry the owner's revision as evidence.
        # Reading this value confers no authority to change the record.
        for node_data in nodes:
            data = node_data["data"]
            record = visited[data["euid"]] if record_type == "instance" else obj
            data["record_revision"] = record.record_revision
        for edge_data in edges:
            data = edge_data["data"]
            data["record_revision"] = included_edges[data["euid"]].record_revision

    boundary_warnings = _boundary_warnings(nodes)
    graph_revision = _graph_revision(nodes, edges)
    return {
        "elements": {"nodes": nodes, "edges": edges},
        "warnings": boundary_warnings,
        "meta": {
            "contract": "dag:v2",
            **_boundary_meta(nodes),
            "service_id": service_id,
            "graph_revision": graph_revision,
            "snapshot_at": snapshot.astimezone(timezone.utc).isoformat(),
            "truncated": truncated,
            "truncation_reason": truncation_reason,
            "effective_limits": {
                "max_depth": depth,
                "max_nodes": max_nodes,
                "max_edges": max_edges,
            },
        },
    }


@timed("graph.build")
def build_visible_graph_v2_payload(
    instances: list[Any],
    lineages: list[Any],
    *,
    service_id: str,
    max_nodes: int,
    max_edges: int,
    snapshot_at: datetime | None = None,
    tenant_scope: frozenset[str | None] | None = None,
    lineage_reader: GraphLineageReader | None = None,
    include_revisions: bool = False,
) -> dict[str, Any]:
    """Build a bounded DAG-v2 view of every instance visible to one session.

    The caller supplies rows already constrained by PostgreSQL/RLS. This builder
    never infers edges from metadata: only persisted lineage whose two endpoints
    are in the visible node set is emitted.
    """

    if not isinstance(max_nodes, int) or isinstance(max_nodes, bool) or max_nodes < 1:
        raise ValueError("max_nodes must be a positive integer")
    if not isinstance(max_edges, int) or isinstance(max_edges, bool) or max_edges < 1:
        raise ValueError("max_edges must be a positive integer")
    snapshot = snapshot_at or datetime.now(timezone.utc)
    if snapshot.tzinfo is None:
        raise ValueError("snapshot_at must include a timezone")

    ordered_instances = sorted(
        (row for row in instances if not bool(getattr(row, "is_deleted", False))),
        key=lambda row: (int(getattr(row, "uid", 0) or 0), str(row.euid or "")),
    )
    selected_instances = ordered_instances[:max_nodes]
    truncated_reasons: set[str] = set()
    if len(ordered_instances) > max_nodes:
        truncated_reasons.add("max_nodes")

    visible: dict[str, Any] = {}
    for instance in selected_instances:
        euid = str(getattr(instance, "euid", "") or "")
        if not euid:
            raise DagV2GraphContractError(
                "Visible graph instance is missing a persisted EUID"
            )
        if euid in visible:
            raise DagV2GraphContractError(
                f"Visible graph contains duplicate instance EUID: {euid}"
            )
        visible[euid] = instance

    included_lineages: list[Any] = []
    ordered_lineages = sorted(
        (row for row in lineages if not bool(getattr(row, "is_deleted", False))),
        key=lambda row: (int(getattr(row, "uid", 0) or 0), str(row.euid or "")),
    )
    for lineage in ordered_lineages:
        parent = getattr(lineage, "parent_instance", None)
        child = getattr(lineage, "child_instance", None)
        if parent is None or child is None:
            if len(included_lineages) >= max_edges:
                truncated_reasons.add("max_edges")
                break
            included_lineages.append(lineage)
            continue
        parent_euid = str(getattr(parent, "euid", "") or "")
        child_euid = str(getattr(child, "euid", "") or "")
        if parent_euid not in visible or child_euid not in visible:
            continue
        _validate_lineage_scope(parent, lineage, child, tenant_scope)
        if _unsupported_reference_boundary(parent):
            continue
        if len(included_lineages) >= max_edges:
            truncated_reasons.add("max_edges")
            break
        included_lineages.append(lineage)

    if lineage_reader is not None and selected_instances:
        lineage_reader.load_references(selected_instances)
    nodes = [
        _v2_node(
            instance,
            record_type="instance",
            service_id=service_id,
            include_revisions=include_revisions,
            tenant_scope=tenant_scope,
            outbound_lineages=(
                lineage_reader.outgoing[int(instance.uid)]
                if lineage_reader is not None
                else None
            ),
        )
        for _euid, instance in sorted(visible.items())
    ]
    edges = _project_graph_edges(nodes, included_lineages, service_id)
    edges = retain_acyclic_edges(nodes, edges)
    _assert_acyclic(nodes, edges)
    if include_revisions:
        for node in nodes:
            data = node["data"]
            data["record_revision"] = visible[data["euid"]].record_revision
        revisions = {edge.euid: edge.record_revision for edge in included_lineages}
        for edge in edges:
            data = edge["data"]
            data["record_revision"] = revisions[data["euid"]]
    boundary_warnings = _boundary_warnings(nodes)
    graph_revision = _graph_revision(nodes, edges)
    return {
        "elements": {"nodes": nodes, "edges": edges},
        "warnings": boundary_warnings,
        "meta": {
            "contract": "dag:v2",
            **_boundary_meta(nodes),
            "service_id": service_id,
            "query_mode": "visible_scope",
            "graph_revision": graph_revision,
            "snapshot_at": snapshot.astimezone(timezone.utc).isoformat(),
            "truncated": bool(truncated_reasons),
            "truncation_reason": (
                "+".join(sorted(truncated_reasons)) if truncated_reasons else None
            ),
            "effective_limits": {
                "max_depth": None,
                "max_nodes": max_nodes,
                "max_edges": max_edges,
            },
        },
    }
