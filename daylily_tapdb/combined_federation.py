"""Caller-scoped pagination over bounded, owner-evaluated combined searches."""

from __future__ import annotations

import secrets
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from daylily_tapdb.federation import (
    _BRIDGE_EVIDENCE,
    _TARGET_FIELDS,
    CombinedTransport,
    DagV2FederationClient,
    FederatedObjectKey,
    FederationContractError,
    FederationOperationError,
    StaleContinuationError,
    _coverage,
    _declared_euid,
    _failure,
    _revision,
    _service_id,
    _success,
)
from daylily_tapdb.services.combined_search import (
    CombinedSearchRequest,
    StaleTraversalError,
)


def _count(value: Any, maximum: int, *, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise FederationContractError("invalid combined count or limit")
    return value


@dataclass
class _Branch:
    root: FederatedObjectKey
    depth: int
    query: CombinedSearchRequest
    edge_limited: bool
    buffered: deque[FederatedObjectKey] = field(default_factory=deque)
    cursor: str | None = None
    received: int = 0
    visited: int = 0
    last_uid: int = 0
    owner_revision: str | None = None
    root_revision: int | None = None
    traversal_shape: tuple[int, int, str | None] | None = None


class CombinedWalk:
    """Visit roots in minimum-distance order, then drain each owner in UID order.

    An XRF lineage is one semantic hop. Its target enters the owning service at
    local depth zero. Identifiers and provenance stay on the originating service.
    A shared XRF can carry many independent assertions but schedules one target.
    """

    def __init__(
        self,
        client: DagV2FederationClient,
        transport: CombinedTransport,
        service: str,
        request: CombinedSearchRequest,
        mode: str,
    ):
        self.client = client
        self.transport = transport
        self.query = request.model_copy(deep=True)
        self.start = FederatedObjectKey(service, request.root_euid)
        self.mode = mode
        self.scope = self._bindings()
        self.token: str | None = None
        self.pending = {self.start: 0}
        self.opened: set[FederatedObjectKey] = set()
        self.caps: dict[str, dict[str, int]] = {}
        self.roots: dict[FederatedObjectKey, tuple[str, str | None]] = {}
        self.branches: deque[_Branch] = deque()
        self.assertions: dict[tuple[str, str], dict[str, Any]] = {}
        self.matches_by_id: dict[FederatedObjectKey, dict[str, Any]] = {}
        self.depths: dict[FederatedObjectKey, int] = {}
        self.receipts: list[dict[str, Any]] = []
        self.failures: list[dict[str, Any]] = []
        self.truncated: set[str] = set()
        self.visited = self.edges = self.jumps = 0

    def _bindings(self) -> tuple:
        if self.client.transport is not self.transport:
            raise FederationContractError("combined transport changed")
        bindings = []
        for target in self.client.targets.values():
            scope = self.transport.combined_scope(target)
            if not isinstance(scope, str) or not scope.strip():
                raise FederationContractError("combined caller scope is required")
            bindings.append((target, scope))
        return self.client.limits, tuple(bindings)

    def matches(
        self, token: str, service: str, request: CombinedSearchRequest, mode: str
    ) -> bool:
        return (
            token == self.token
            and service == self.start.service_id
            and request == self.query
            and mode == self.mode
            and self.scope == self._bindings()
        )

    async def _limits(self, service_id: str) -> dict[str, int]:
        if service_id not in self.caps:
            target = self.client._target(service_id)
            await self.client._validated_manifest(target)
            info = await self.transport.combined_capabilities(target)
            if (
                info.get("contract") != "dag:combined:v1"
                or info.get("service_id") != service_id
            ):
                raise FederationContractError("combined contract is unavailable")
            self.caps[service_id] = {
                name: _count(info[name], maximum, minimum=1)
                for name, maximum in (
                    ("max_depth", 8),
                    ("max_nodes", 1000),
                    ("max_edges", 5000),
                    ("max_page_size", 100),
                )
            }
        return self.caps[service_id]

    def _failure(self, root: FederatedObjectKey, exc: Exception) -> None:
        # Neither owner error text nor URLs/credentials belong in a public receipt.
        if self.mode == "strict" or root == self.start:
            raise FederationOperationError(
                f"required combined search failed on {root.service_id}"
            ) from None
        failure = _failure(root.service_id, "combined_search", exc)
        self.failures.append(failure)
        self.receipts.append(failure)

    def _bind(
        self,
        root: FederatedObjectKey,
        spec: str,
        tenant: str | None,
        *,
        authoritative: bool = False,
    ) -> None:
        prior = self.roots.get(root)
        if prior:
            # An assertion may omit the tenant. The owner's explicit null,
            # however, is a shared target and must agree with any prior claim.
            known = prior[1] is not None or root in self.opened
            supplied = tenant is not None or authoritative
            if prior[0] != spec or (known and supplied and prior[1] != tenant):
                raise FederationContractError("conflicting external target binding")
        if not prior or tenant is not None:
            self.roots[root] = (spec, tenant)

    def _follow(self, branch: _Branch, assertion: dict[str, Any]) -> None:
        service = branch.root.service_id
        if (
            set(assertion)
            - _BRIDGE_EVIDENCE
            - _TARGET_FIELDS
            - {
                "source_euid",
                "source_euid_spec_version",
                "depth",
            }
        ):
            raise FederationContractError("unknown assertion fields")
        for name in (
            "source_revision",
            "lineage_revision",
            "external_reference_revision",
        ):
            _count(assertion.get(name), 2**63 - 1)
        target = FederatedObjectKey(
            _service_id(assertion["target_service_id"]),
            _declared_euid(assertion, "target_object_euid"),
        )
        lineage = _declared_euid(assertion, "lineage_euid")
        _declared_euid(assertion, "external_reference_euid")
        _declared_euid(assertion, "source_euid")
        for name in (
            "asserted_at",
            "assertion_authority",
            "assertion_provenance",
            "relationship_type",
        ):
            if not isinstance(assertion[name], str) or not assertion[name].strip():
                raise FederationContractError("incomplete external assertion")
        if (
            self.query.direction == "child_to_parent"
            or self.query.relationship_types
            and assertion["relationship_type"] not in self.query.relationship_types
        ):
            raise FederationContractError("unexpected external assertion")
        depth = branch.depth + _count(
            assertion["depth"], branch.query.max_depth, minimum=1
        )
        evidence = dict(assertion, source_service_id=service)
        del evidence["depth"]
        prior = self.assertions.setdefault((service, lineage), evidence)
        if prior != evidence:
            raise FederationContractError("conflicting lineage assertion")
        self._bind(
            target,
            assertion["target_euid_spec_version"],
            assertion.get("target_tenant_id"),
        )
        if target not in self.opened and target != branch.root:
            self.pending[target] = min(self.pending.get(target, depth), depth)

    async def _fetch(self, branch: _Branch) -> None:
        root, query = branch.root, branch.query
        target = self.client._target(root.service_id)
        payload = await self.transport.combined_search(
            target, request=query.model_dump(mode="json") | {"cursor": branch.cursor}
        )
        meta, page, traversal = payload["meta"], payload["page"], payload["traversal"]
        if (
            meta["contract"] != "dag:combined:v1"
            or meta["service_id"] != root.service_id
            or _declared_euid(meta, "root_euid") != root.euid
        ):
            raise FederationContractError("combined owner identity mismatch")
        revision = _revision(meta.get("owner_revision"))
        root_revision = _count(meta.get("root_revision"), 2**63 - 1)
        if branch.cursor and (
            revision != branch.owner_revision or root_revision != branch.root_revision
        ):
            raise StaleContinuationError("owner traversal changed between pages")
        branch.owner_revision, branch.root_revision = revision, root_revision
        self._bind(
            root,
            meta["root_euid_spec_version"],
            meta["root_tenant_id"],
            authoritative=True,
        )
        items, cursor = payload["items"], page["next_cursor"]
        if (
            not isinstance(items, list)
            or len(items) > query.limit
            or page["returned"] != len(items)
            or page["limit"] != query.limit
            or cursor is not None
            and (
                not isinstance(cursor, str)
                or not cursor
                or cursor == branch.cursor
                or not items
            )
        ):
            raise FederationContractError("invalid combined owner page")
        count = _count(traversal["visited"], query.max_nodes, minimum=1)
        edges = _count(
            traversal["edges"], 0 if branch.edge_limited else query.max_edges
        )
        reason = traversal["reason"]
        if traversal["truncated"] is not (reason is not None) or reason not in (
            None,
            "max_nodes",
            "max_depth",
            "max_edges",
        ):
            raise FederationContractError("invalid traversal limit")
        shape = count, edges, reason
        if branch.cursor and branch.traversal_shape != shape:
            raise StaleContinuationError("owner traversal changed between pages")
        branch.traversal_shape = shape
        # The owner sees the forced depth-zero limit. Only its lookahead
        # can establish whether the global edge budget omitted anything.
        if branch.edge_limited and reason == "max_depth":
            reason = "max_edges"
        if not branch.cursor:
            refs, blocked = traversal["assertions"], traversal["blocked_references"]
            if (
                not isinstance(refs, list)
                or not isinstance(blocked, list)
                or len(refs) + len(blocked) > edges
            ):
                raise FederationContractError("invalid external assertion count")
            for stopped in blocked:
                if stopped["code"] != "unsupported_external_reference":
                    raise FederationContractError("invalid reference boundary")
                if self.mode == "strict":
                    raise FederationOperationError("unsupported external reference")
                failure = dict(
                    service_id=root.service_id,
                    operation="combined_search",
                    lineage_euid=_declared_euid(stopped, "lineage_euid"),
                    status="failed",
                    coverage="blocked",
                    reason=stopped["code"],
                )
                self.failures.append(failure)
                self.receipts.append(failure)
            if reason:
                self.truncated.add(reason)
            branch.visited = count
            self.visited += count
            self.edges += edges
            for ref in refs:
                self._follow(branch, ref)
        branch.received += len(items)
        if branch.received > branch.visited or (
            cursor and branch.received >= branch.visited
        ):
            raise FederationContractError("owner exceeded traversal result bound")
        for row in items:
            uid = _count(row["uid"], 2**63 - 1, minimum=branch.last_uid + 1)
            _count(row.get("record_revision"), 2**63 - 1)
            key = FederatedObjectKey(root.service_id, _declared_euid(row))
            depth = _count(row["depth"], query.max_depth)
            if (
                row["service"] != root.service_id
                or row["record_type"] != "instance"
                or (depth == 0) != (key == root)
                or key == root
                and row["record_revision"] != root_revision
                or depth == 0
                and not query.include_root
            ):
                raise FederationContractError("invalid owner result")
            branch.last_uid = uid
            if key == self.start and not self.query.include_root:
                continue
            item = dict(row, service_id=key.service_id, global_id=key.global_id)
            del item["depth"]
            distance = branch.depth + depth
            prior = self.matches_by_id.get(key)
            if prior is not None:
                if prior != item:
                    raise FederationContractError(
                        "conflicting duplicate combined result"
                    )
                self.depths[key] = min(self.depths[key], distance)
                continue
            self.matches_by_id[key] = item
            self.depths[key] = distance
            branch.buffered.append(key)
        branch.cursor = cursor
        self.receipts.append(
            _success(
                root.service_id,
                "combined_search",
                root_euid=root.euid,
                root_revision=root_revision,
                owner_revision=revision,
                coverage="truncated" if reason else "complete",
                truncated_reasons=[reason] if reason else [],
                item_count=len(items),
            )
        )

    def _stop_discovery(self, root: FederatedObjectKey, reason: str) -> None:
        self.truncated.add(reason)
        owners = {root.service_id, *(key.service_id for key in self.pending)}
        for owner in sorted(owners):
            self.receipts.append(
                {
                    "service_id": owner,
                    "operation": "combined_search",
                    "status": "not_traversed",
                    "coverage": "truncated",
                    "truncated_reasons": [reason],
                }
            )
        self.pending.clear()

    async def _discover(self) -> None:
        while self.pending:
            root = min(self.pending, key=lambda key: (self.pending[key], key))
            depth = self.pending.pop(root)
            if self.visited >= self.query.max_nodes:
                self._stop_discovery(root, "max_nodes")
                break
            if root != self.start:
                if self.jumps >= self.client.limits.max_external_jumps:
                    self._stop_discovery(root, "max_external_jumps")
                    break
                self.jumps += 1
            try:
                caps = await self._limits(root.service_id)
                remaining = self.query.max_depth - depth
                edge_limited = self.edges == self.query.max_edges and remaining > 0
                if edge_limited:
                    remaining = 0
                query = self.query.model_copy(
                    update={
                        "root_euid": root.euid,
                        "include_root": root != self.start or self.query.include_root,
                        "max_depth": min(remaining, caps["max_depth"]),
                        "max_nodes": min(
                            self.query.max_nodes - self.visited, caps["max_nodes"]
                        ),
                        "max_edges": min(
                            max(1, self.query.max_edges - self.edges), caps["max_edges"]
                        ),
                        "limit": min(self.query.limit, caps["max_page_size"]),
                        "project_references": True,
                    }
                )
                branch = _Branch(root, depth, query, edge_limited=edge_limited)
                await self._fetch(branch)
            except FederationOperationError:
                raise
            except FederationContractError:
                if root.service_id in self.caps:
                    raise
                self._failure(root, FederationContractError("service unsupported"))
            except (KeyError, ValueError, TypeError, AttributeError) as exc:
                raise FederationContractError("malformed combined response") from exc
            except Exception as exc:
                self._failure(root, exc)
            else:
                self.branches.append(branch)
            self.opened.add(root)

    async def _advance(self, branch: _Branch) -> None:
        try:
            await self._fetch(branch)
        except StaleTraversalError:
            raise StaleContinuationError(
                "owner traversal changed between pages"
            ) from None
        except (PermissionError, FileNotFoundError):
            raise StaleContinuationError("owner scope changed between pages") from None
        except FederationContractError:
            raise
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise FederationContractError("malformed combined response") from exc
        except Exception as exc:
            self._failure(branch.root, exc)
            branch.cursor = None

    async def _match(self, key: FederatedObjectKey) -> dict[str, Any]:
        # Only another root on the same owner can improve this distance.
        # Owner pages are strictly UID ordered. Stop at this UID or when
        # even the nearest possible match cannot shorten the path.
        item = self.matches_by_id[key]
        for other in self.branches:
            if other.root.service_id != key.service_id:
                continue
            nearest = other.depth + (0 if other.root == key else 1)
            while (
                other.cursor
                and other.last_uid < item["uid"]
                and nearest < self.depths[key]
            ):
                await self._advance(other)
        return dict(item, depth=self.depths[key])

    async def page(self) -> dict[str, Any]:
        if self.token is None:
            await self._discover()
        items: list[dict[str, Any]] = []
        while self.branches and len(items) < self.query.limit:
            branch = self.branches[0]
            if branch.buffered:
                items.append(await self._match(branch.buffered.popleft()))
            elif branch.cursor:
                await self._advance(branch)
            else:
                self.branches.popleft()
        self.token = (
            secrets.token_urlsafe(32)
            if any(b.buffered or b.cursor for b in self.branches)
            else None
        )
        if self._bindings() != self.scope:
            raise StaleContinuationError("caller scope changed during combined search")
        return deepcopy(
            {
                "coverage": _coverage(
                    self.receipts,
                    self.failures,
                    self.truncated,
                    pending=self.token is not None,
                ),
                "items": items,
                "receipts": self.receipts,
                "warnings": self.failures,
                "assertions": list(self.assertions.values()),
                "page": {
                    "returned": len(items),
                    "limit": self.query.limit,
                    "next_cursor": self.token,
                },
                "meta": {
                    "contract": "tapdb.federation:combined:v1",
                    "mode": self.mode,
                    "partial": bool(self.failures),
                    "truncated": bool(self.truncated),
                    "truncated_reasons": sorted(self.truncated),
                    "visited": self.visited,
                    "edges": self.edges,
                    "jumps": self.jumps,
                },
            }
        )
