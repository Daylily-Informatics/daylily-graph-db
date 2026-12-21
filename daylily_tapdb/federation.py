"""Bounded DAG-v2 federation without credentials, discovery, or HTTP policy.

Applications provide an authenticated transport and an exact fleet inventory.
TapDB validates every service contract and composes neutral graph/search payloads;
it never discovers services, forwards credentials, retries alternate endpoints, or
falls back to an older graph contract.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from graphlib import CycleError, TopologicalSorter
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    Mapping,
    Protocol,
    Sequence,
    runtime_checkable,
)
from urllib.parse import urlsplit

from daylily_tapdb.dag_contract import validate_dag_v2_manifest
from daylily_tapdb.euid import exact_euid_key, parse_euid
from daylily_tapdb.services.combined_search import CombinedSearchRequest
from daylily_tapdb.services.federation_reverse import ReverseReferenceRequest
from daylily_tapdb.services.graph_errors import (
    NODE_ERROR_MESSAGES,
    RELATIONSHIP_ERROR_MESSAGES,
    add_issue,
    prune_stopped_branches,
    relationship_error,
    retain_acyclic_edges,
    stop_node,
)

if TYPE_CHECKING:
    from daylily_tapdb.combined_federation import CombinedWalk

_SERVICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SEARCH_FILTERS = {
    "q",
    "euid",
    "record_type",
    "category",
    "type",
    "subtype",
    "tenant_id",
    "relationship_type",
    "external_service_id",
    "external_object_euid",
    "external_euid_spec_version",
    "external_namespace",
    "external_kind",
    "external_value",
    "external_relationship_type",
    "cursor",
}
_OPAQUE_IDENTIFIER_FIELDS = frozenset(
    {
        "namespace",
        "kind",
        "value",
        "scope",
        "canonical_uri",
        "relationship_type",
        "assertion_authority",
        "asserted_at",
        "assertion_provenance",
        "external_reference_euid",
        "external_reference_euid_spec_version",
        "lineage_euid",
        "lineage_euid_spec_version",
        "source_revision",
        "lineage_revision",
        "external_reference_revision",
    }
)
_BRIDGE_EVIDENCE = _OPAQUE_IDENTIFIER_FIELDS - {
    "namespace",
    "kind",
    "value",
    "scope",
    "canonical_uri",
}
_TARGET_FIELDS = {
    "target_service_id",
    "target_object_euid",
    "target_euid_spec_version",
    "target_tenant_id",
    "target_object_kind",
}


class FederationContractError(ValueError):
    """A fleet target or remote DAG-v2 payload violated the exact contract."""


class FederationOperationError(RuntimeError):
    """A federated operation could not produce a trustworthy result."""


class StaleContinuationError(FederationContractError):
    """A previously admitted query, revision or authorization scope changed."""


def _mode(mode: str) -> None:
    if mode not in ("strict", "partial"):
        raise ValueError("mode must be strict or partial")


def _revision(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise FederationContractError("owner revision is required")
    return value


def _service_id(value: Any) -> str:
    if not isinstance(value, str) or value != value.strip() or not value:
        raise ValueError("service_id must be a non-empty exact string")
    if len(value) > 128 or _SERVICE_ID_RE.fullmatch(value) is None:
        raise ValueError(
            "service_id must start with an alphanumeric character and contain "
            "only alphanumerics, '.', '_' or '-'"
        )
    return value


def _declared_euid(item: Mapping[str, Any], field: str = "euid") -> str:
    contract = (
        "target_euid_spec_version"
        if field == "target_object_euid"
        else f"{field}_spec_version"
    )
    return str(parse_euid(item.get(field), spec_version=item.get(contract)).canonical)


@dataclass(frozen=True)
class DagServiceTarget:
    """One exact, caller-admitted DAG-v2 service endpoint."""

    service_id: str
    base_url: str

    def __post_init__(self) -> None:
        _service_id(self.service_id)
        parsed = urlsplit(self.base_url)
        if (
            self.base_url != self.base_url.strip()
            or parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError(
                "base_url must be an exact credential-free HTTPS service origin"
            )


@dataclass(frozen=True, order=True)
class FederatedObjectKey:
    """Collision-free identity for one persisted object in one service."""

    service_id: str
    euid: str

    def __post_init__(self) -> None:
        _service_id(self.service_id)
        exact_euid_key(self.euid)

    @property
    def global_id(self) -> str:
        return f"{self.service_id}::{self.euid}"


@dataclass(frozen=True)
class FederationLimits:
    """Global operation bounds; callers may only choose equal or lower values."""

    max_services: int = 32
    concurrency: int = 8
    max_external_jumps: int = 32
    max_nodes: int = 5_000
    search_limit: int = 100
    deadline_seconds: float = 30.0

    def __post_init__(self) -> None:
        integer_limits = {
            "max_services": (self.max_services, 32),
            "concurrency": (self.concurrency, 8),
            "max_external_jumps": (self.max_external_jumps, 32),
            "max_nodes": (self.max_nodes, 5_000),
            "search_limit": (self.search_limit, 100),
        }
        for name, (value, ceiling) in integer_limits.items():
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value < 1
                or value > ceiling
            ):
                raise ValueError(f"{name} must be an integer from 1 through {ceiling}")
        if (
            not isinstance(self.deadline_seconds, (int, float))
            or isinstance(self.deadline_seconds, bool)
            or self.deadline_seconds <= 0
            or self.deadline_seconds > 30
        ):
            raise ValueError("deadline_seconds must be greater than 0 and at most 30")


@runtime_checkable
class DagV2Transport(Protocol):
    """Application-owned authenticated transport for exact DAG-v2 operations."""

    async def manifest(self, target: DagServiceTarget) -> Mapping[str, Any]: ...

    async def search(
        self, target: DagServiceTarget, *, params: Mapping[str, Any]
    ) -> Mapping[str, Any]: ...

    async def object(
        self, target: DagServiceTarget, *, euid: str
    ) -> Mapping[str, Any] | None: ...

    async def graph(
        self,
        target: DagServiceTarget,
        *,
        euid: str,
        depth: int,
        max_nodes: int,
    ) -> Mapping[str, Any]: ...


@runtime_checkable
class ReverseTransport(DagV2Transport, Protocol):
    """An admitted owner that can search its own incoming references."""

    async def reverse_references(
        self, target: DagServiceTarget, *, request: Mapping[str, Any]
    ) -> Mapping[str, Any]: ...


@runtime_checkable
class CombinedTransport(DagV2Transport, Protocol):
    """Caller-owned authenticated access to the separate dag:combined:v1 contract."""

    def combined_scope(self, target: DagServiceTarget) -> str:
        """Current principal, tenant and permission binding, never credentials."""
        ...

    async def combined_capabilities(
        self, target: DagServiceTarget
    ) -> Mapping[str, Any]:
        """GET /api/dag/combined/v1/capabilities."""
        ...

    async def combined_search(
        self, target: DagServiceTarget, *, request: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        """POST /api/dag/combined/v1/search with the structured local request."""
        ...


def _failure(service_id: str, operation: str, exc: BaseException) -> dict[str, Any]:
    # No remote exception text, class names, URLs or hidden endpoint identities.
    if isinstance(exc, PermissionError):
        outcome = "restricted"
    elif isinstance(exc, FileNotFoundError):
        outcome = "missing"
    elif isinstance(exc, FederationContractError):
        outcome = "unsupported"
    else:
        outcome = "unavailable"
    return {
        "service_id": service_id,
        "operation": operation,
        "status": "failed",
        "coverage": outcome,
    }


def _success(service_id: str, operation: str, **detail: Any) -> dict[str, Any]:
    return {
        "service_id": service_id,
        "operation": operation,
        "status": "success",
        "coverage": "complete",
        **detail,
    }


def _coverage(
    receipts: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    truncated: set[str],
    *,
    pending: bool = False,
) -> dict[str, Any]:
    """Keep failure classes, traversal bounds and unconsumed pages independent."""
    by_outcome: dict[str, set[str]] = {}
    revisions: dict[tuple[str, str], dict[str, Any]] = {}
    for row in receipts + warnings:
        state = row.get("coverage", "blocked")
        if state != "complete":
            by_outcome.setdefault(state, set()).add(row["service_id"])
        if "owner_revision" in row:
            key = row["service_id"], row.get("root_euid", "")
            revisions[key] = {
                field: row[field]
                for field in (
                    "service_id",
                    "root_euid",
                    "root_revision",
                    "owner_revision",
                )
                if field in row
            }
    return {
        "complete": not (warnings or truncated or pending or by_outcome),
        "pending_pages": pending,
        "owners_by_outcome": {
            key: sorted(owners) for key, owners in sorted(by_outcome.items())
        },
        "truncated_reasons": sorted(truncated),
        "owner_revisions": [revisions[key] for key in sorted(revisions)],
    }


def _assert_global_acyclic(
    nodes: Mapping[str, Mapping[str, Any]],
    edges: Mapping[str, Mapping[str, Any]],
) -> None:
    graph: TopologicalSorter[str] = TopologicalSorter()
    for edge in edges.values():
        data = edge.get("data")
        if not isinstance(data, Mapping):
            raise FederationContractError("federated edge data is malformed")
        source = str(data.get("source") or "")
        target = str(data.get("target") or "")
        if source in nodes and target in nodes:
            graph.add(target, source)
    try:
        graph.prepare()
    except CycleError as exc:
        raise FederationContractError("cycle detected in federated DAG") from exc


class DagV2FederationClient:
    """Validate and compose an exact fleet's DAG-v2 data under hard bounds."""

    def __init__(
        self,
        targets: Sequence[DagServiceTarget],
        transport: DagV2Transport,
        *,
        limits: FederationLimits | None = None,
    ) -> None:
        self.limits = limits or FederationLimits()
        if not isinstance(targets, Sequence) or isinstance(targets, (str, bytes)):
            raise ValueError("targets must be a sequence of DagServiceTarget values")
        if not targets:
            raise ValueError("at least one exact service target is required")
        if len(targets) > self.limits.max_services:
            raise ValueError("target count exceeds max_services")
        indexed: dict[str, DagServiceTarget] = {}
        for target in targets:
            if not isinstance(target, DagServiceTarget):
                raise ValueError("targets must contain only DagServiceTarget values")
            if target.service_id in indexed:
                raise ValueError(f"duplicate service_id: {target.service_id}")
            indexed[target.service_id] = target
        required = ("manifest", "search", "object", "graph")
        if any(not callable(getattr(transport, name, None)) for name in required):
            raise ValueError("transport must implement the DagV2Transport protocol")
        self.targets = dict(sorted(indexed.items()))
        self.transport = transport
        self._combined: CombinedWalk | None = None
        self._combined_lock = asyncio.Lock()

    async def combined_search(
        self,
        *,
        service_id: str,
        request: CombinedSearchRequest,
        mode: Literal["strict", "partial"] = "strict",
        continuation: str | None = None,
    ) -> dict[str, Any]:
        """Start or continue one explicit federated walk on this caller-scoped client.

        Retain this client for page.next_cursor. Starting another search retires the
        old cursor. Even a rejected page request consumes its token.
        Never share clients between users.
        """
        from daylily_tapdb.combined_federation import CombinedWalk

        async with self._combined_lock:
            # Every attempt retires the previous continuation, including
            # rejected services, limits or modes. Only a new page can renew it.
            walk, self._combined = self._combined, None
            self._target(service_id)
            if not isinstance(self.transport, CombinedTransport):
                raise FederationContractError("combined transport is required")
            if not isinstance(request, CombinedSearchRequest) or request.cursor:
                raise ValueError("use a CombinedSearchRequest without a local cursor")
            if (
                request.limit > self.limits.search_limit
                or request.max_nodes > self.limits.max_nodes
            ):
                raise ValueError("request exceeds federation limits")
            _mode(mode)
            if continuation is None:
                walk = CombinedWalk(self, self.transport, service_id, request, mode)
            elif walk is None or not walk.matches(
                continuation, service_id, request, mode
            ):
                raise StaleContinuationError(
                    "expired or mismatched combined continuation"
                )
            try:
                async with asyncio.timeout(self.limits.deadline_seconds):
                    result: dict[str, Any] = await walk.page()
            except TimeoutError as exc:
                raise FederationOperationError(
                    "combined search deadline exceeded"
                ) from exc
            if result["page"]["next_cursor"]:
                self._combined = walk
            return result

    async def combined_export(
        self,
        *,
        service_id: str,
        request: CombinedSearchRequest,
        mode: Literal["strict", "partial"] = "strict",
    ) -> dict[str, Any]:
        """Drain one walk. Its final receipts, coverage and assertions are cumulative."""
        cursor = None
        items: list[dict[str, Any]] = []
        while True:
            page = await self.combined_search(
                service_id=service_id, request=request, mode=mode, continuation=cursor
            )
            items.extend(page["items"])
            cursor = page.pop("page")["next_cursor"]
            if cursor is None:
                return {**page, "items": items, "returned": len(items)}

    async def reverse_references(
        self,
        *,
        service_id: str,
        request: ReverseReferenceRequest,
    ) -> dict[str, Any]:
        """One page from one explicit assertion owner. No remote target is opened."""
        target = self._target(service_id)
        if not isinstance(self.transport, ReverseTransport):
            raise FederationContractError("reverse reference transport is required")
        if not isinstance(request, ReverseReferenceRequest):
            raise ValueError("a ReverseReferenceRequest is required")
        if request.limit > self.limits.search_limit:
            raise ValueError("request exceeds federation limits")
        try:
            async with asyncio.timeout(self.limits.deadline_seconds):
                manifest = await self._validated_manifest(target)
                if request.limit > manifest["limits"]["max_search_page_size"]:
                    raise FederationContractError("owner page limit exceeded")
                result = await self.transport.reverse_references(
                    target, request=request.model_dump(mode="json")
                )
        except FederationContractError:
            raise
        except Exception as exc:
            status = _failure(service_id, "reverse", exc)["coverage"]
            raise FederationOperationError(f"reverse lookup failed: {status}") from None

        try:
            meta, page, items = result["meta"], result["page"], result["items"]
            cursor = page["next_cursor"]
            if (
                meta["service_id"] != service_id
                or meta["contract"] != "dag:reverse:v1"
                or not isinstance(items, list)
                or len(items) > request.limit
                or page["returned"] != len(items)
                or page["limit"] != request.limit
                or cursor is not None
                and (
                    not isinstance(cursor, str)
                    or not cursor
                    or cursor == request.cursor
                    or not items
                )
                or meta["truncation_reason"] not in (None, "max_edges")
                or meta["truncated"] is not (meta["truncation_reason"] is not None)
            ):
                raise FederationContractError("invalid reverse reference page")
            requested = {
                (t.target_service_id, t.target_object_euid, t.target_euid_spec_version)
                for t in request.targets
            }
            for item in items:
                binding = (
                    item["target_service_id"],
                    _declared_euid(item, "target_object_euid"),
                    item["target_euid_spec_version"],
                )
                if (
                    binding not in requested
                    or item["source_service_id"] != service_id
                    or request.relationship_type is not None
                    and item["relationship_type"] != request.relationship_type
                    or request.assertion_authority is not None
                    and item["assertion_authority"] != request.assertion_authority
                ):
                    raise FederationContractError("unexpected reverse assertion")
                for name in ("source_euid", "lineage_euid", "external_reference_euid"):
                    _declared_euid(item, name)
            revision = _revision(meta["owner_revision"])
        except (KeyError, TypeError, ValueError) as exc:
            raise FederationContractError("invalid reverse reference evidence") from exc
        reasons = {"max_edges"} if meta["truncated"] else set()
        receipts = [
            _success(
                service_id,
                "reverse",
                owner_revision=revision,
                item_count=len(items),
                coverage="truncated" if reasons else "complete",
            )
        ]
        return {
            "meta": meta,
            "items": items,
            "page": page,
            "receipts": receipts,
            "coverage": _coverage(receipts, [], reasons, pending=cursor is not None),
        }

    def _target(self, service_id: str) -> DagServiceTarget:
        try:
            return self.targets[_service_id(service_id)]
        except KeyError as exc:
            raise FederationContractError(
                f"service is not admitted to this operation: {service_id}"
            ) from exc

    async def _validated_manifest(self, target: DagServiceTarget) -> dict[str, Any]:
        payload = dict(await self.transport.manifest(target))
        reason = validate_dag_v2_manifest(
            payload, expected_service_id=target.service_id
        )
        if reason is not None:
            raise FederationContractError(
                f"{target.service_id} manifest rejected: {reason.value}"
            )
        return payload

    @staticmethod
    def _validate_search_payload(
        payload: Mapping[str, Any], *, service_id: str
    ) -> list[dict[str, Any]]:
        meta = payload.get("meta")
        if (
            not isinstance(meta, Mapping)
            or meta.get("contract") != "dag:v2"
            or meta.get("service_id") != service_id
        ):
            raise FederationContractError("search payload has invalid DAG-v2 metadata")
        raw_items = payload.get("items")
        if not isinstance(raw_items, list):
            raise FederationContractError("search payload items must be a list")
        items: list[dict[str, Any]] = []
        for raw in raw_items:
            if not isinstance(raw, Mapping):
                raise FederationContractError("search item must be an object")
            item = dict(raw)
            if item.get("service_id") != service_id:
                raise FederationContractError("search item service_id mismatch")
            _declared_euid(item)
            items.append(item)
        return items

    async def search(
        self,
        *,
        filters: Mapping[str, str] | None = None,
        limit: int | None = None,
        mode: Literal["strict", "partial"] = "strict",
    ) -> dict[str, Any]:
        """Search every admitted service in parallel with explicit receipts."""

        _mode(mode)
        effective_limit = self.limits.search_limit if limit is None else limit
        if (
            not isinstance(effective_limit, int)
            or isinstance(effective_limit, bool)
            or not 1 <= effective_limit <= self.limits.search_limit
        ):
            raise ValueError("limit exceeds the federation search limit")
        params: dict[str, Any] = {}
        for key, value in dict(filters or {}).items():
            if key not in _SEARCH_FILTERS:
                raise ValueError(f"unsupported DAG-v2 search filter: {key}")
            if not isinstance(value, str):
                raise ValueError(f"search filter {key} must be a string")
            params[key] = value
        params["limit"] = effective_limit
        semaphore = asyncio.Semaphore(self.limits.concurrency)

        async def one(
            target: DagServiceTarget,
        ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            async with semaphore:
                try:
                    manifest = await self._validated_manifest(target)
                    service_limit = int(manifest["limits"]["max_search_page_size"])
                    service_params = dict(params)
                    service_params["limit"] = min(effective_limit, service_limit)
                    payload = await self.transport.search(target, params=service_params)
                    items = self._validate_search_payload(
                        payload, service_id=target.service_id
                    )
                    return items, _success(
                        target.service_id,
                        "search",
                        item_count=len(items),
                        coverage="truncated"
                        if payload.get("page", {}).get("next_cursor")
                        else "complete",
                    )
                except Exception as exc:
                    return [], _failure(target.service_id, "search", exc)

        try:
            async with asyncio.timeout(self.limits.deadline_seconds):
                outcomes = await asyncio.gather(
                    *(one(target) for target in self.targets.values())
                )
        except TimeoutError as exc:
            raise FederationOperationError(
                "federated search deadline exceeded"
            ) from exc

        successful = [
            receipt for _items, receipt in outcomes if receipt["status"] == "success"
        ]
        if not successful:
            raise FederationOperationError("every admitted service failed search")
        if mode == "strict" and len(successful) != len(outcomes):
            raise FederationOperationError("required owner search failed")
        deduplicated: dict[str, dict[str, Any]] = {}
        for items, _receipt in outcomes:
            for item in items:
                global_id = f"{item['service_id']}::{item['euid']}"
                candidate = dict(item, global_id=global_id)
                prior = deduplicated.get(global_id)
                if prior is not None and prior != candidate:
                    raise FederationContractError(
                        f"conflicting duplicate search result: {global_id}"
                    )
                deduplicated[global_id] = candidate
        ordered = [deduplicated[key] for key in sorted(deduplicated)][:effective_limit]
        receipts = [receipt for _items, receipt in outcomes]
        failures = [item for item in receipts if item["status"] == "failed"]
        truncated = set()
        if any(item["coverage"] == "truncated" for item in successful):
            truncated.add("owner_page")
        if len(deduplicated) > effective_limit:
            truncated.add("search_limit")
        return {
            "items": ordered,
            "receipts": receipts,
            "warnings": failures,
            "coverage": _coverage(receipts, failures, truncated),
            "meta": {
                "contract": "tapdb.federation:v1",
                "partial": bool(failures),
                "mode": mode,
                "truncated": bool(truncated),
                "truncated_reasons": sorted(truncated),
                "service_count": len(self.targets),
                "result_count": len(ordered),
                "limits": asdict(self.limits),
            },
        }

    async def resolve_owner(
        self, euid: str, *, service_id: str | None = None
    ) -> FederatedObjectKey:
        """Resolve one owner by parallel exact lookup; never infer via search."""

        exact_euid = exact_euid_key(euid)
        targets = (
            self.targets.values() if service_id is None else (self._target(service_id),)
        )
        semaphore = asyncio.Semaphore(self.limits.concurrency)

        async def one(
            target: DagServiceTarget,
        ) -> tuple[FederatedObjectKey | None, dict[str, Any]]:
            async with semaphore:
                try:
                    await self._validated_manifest(target)
                    payload = await self.transport.object(target, euid=exact_euid)
                    if payload is None:
                        return None, _success(
                            target.service_id, "exact_lookup", found=False
                        )
                    self._validate_object(payload, target.service_id, exact_euid)
                    return FederatedObjectKey(target.service_id, exact_euid), _success(
                        target.service_id, "exact_lookup", found=True
                    )
                except Exception as exc:
                    return None, _failure(target.service_id, "exact_lookup", exc)

        try:
            async with asyncio.timeout(self.limits.deadline_seconds):
                outcomes = await asyncio.gather(*(one(target) for target in targets))
        except TimeoutError as exc:
            raise FederationOperationError(
                "owner-resolution deadline exceeded"
            ) from exc
        failures = [
            receipt for _key, receipt in outcomes if receipt["status"] == "failed"
        ]
        if failures:
            failed_services = ", ".join(item["service_id"] for item in failures)
            raise FederationOperationError(
                "owner resolution requires every exact lookup to succeed; "
                f"failed services: {failed_services}"
            )
        winners = [key for key, _receipt in outcomes if key is not None]
        if len(winners) > 1:
            owners = ", ".join(key.service_id for key in winners)
            raise FederationContractError(
                f"object is claimed by multiple services: {owners}"
            )
        if not winners:
            raise LookupError("no admitted service owns the exact EUID")
        return winners[0]

    @staticmethod
    def _validate_boundary(data: Mapping[str, Any]) -> None:
        boundary = data.get("traversal_boundary")
        if boundary is None:
            return
        if (
            isinstance(boundary, Mapping)
            and isinstance(boundary.get("code"), str)
            and boundary["code"] in NODE_ERROR_MESSAGES
        ):
            if (
                set(boundary) != {"code", "status", "message"}
                or boundary.get("status") != "not_traversed"
                or boundary.get("message") != NODE_ERROR_MESSAGES[boundary["code"]]
                or data.get("expandable") is not False
                or data.get("external_refs") != []
                or data.get("external_identifiers") != []
                or data.get("properties") != {}
                or data.get("presentation") != {}
            ):
                raise FederationContractError("invalid node-error boundary")
            return
        if (
            not isinstance(boundary, Mapping)
            or set(boundary)
            != {"code", "status", "reference_version", "supported_version", "message"}
            or boundary.get("code") != "unsupported_external_reference"
            or boundary.get("status") != "not_traversed"
            or boundary.get("reference_version") != data.get("version")
            or boundary.get("reference_version") == boundary.get("supported_version")
            or not all(
                isinstance(boundary.get(field), str) and 0 < len(boundary[field]) <= 512
                for field in ("reference_version", "supported_version", "message")
            )
            or data.get("record_type") != "instance"
            or (data.get("category"), data.get("type"), data.get("subtype"))
            not in {
                ("reference", "external_identifier", "tapdb_object"),
                ("reference", "external_identifier", "opaque"),
            }
            or data.get("expandable") is not False
            or data.get("external_refs") != []
            or data.get("external_identifiers") != []
            or data.get("properties") != {}
        ):
            raise FederationContractError("invalid unsupported-reference boundary")

    @staticmethod
    def _validate_node_projection(data: Mapping[str, Any]) -> None:
        for field in (
            "record_type",
            "category",
            "type",
            "subtype",
            "version",
            "display_label",
        ):
            if data.get(field) is not None and not isinstance(data[field], str):
                raise FederationContractError(
                    "node display coordinates must be strings"
                )
        for field in ("properties", "presentation"):
            if field in data and not isinstance(data[field], Mapping):
                raise FederationContractError("node projection must be an object")
        for field in ("external_refs", "external_identifiers"):
            if not isinstance(data.get(field, []), list):
                raise FederationContractError(
                    "graph external projections must be lists"
                )
            for item in data.get(field, []):
                if not isinstance(item, Mapping):
                    raise FederationContractError(
                        "external projection must be an object"
                    )
                if (
                    field == "external_identifiers"
                    and set(item) - _OPAQUE_IDENTIFIER_FIELDS
                ):
                    raise FederationContractError(
                        "opaque identifier projection has unsupported fields"
                    )
                if field == "external_refs":
                    if set(item) - _BRIDGE_EVIDENCE - _TARGET_FIELDS:
                        raise FederationContractError(
                            "unexpected external assertion field"
                        )
                    _service_id(item.get("target_service_id"))
                    _declared_euid(item, "target_object_euid")
                _declared_euid(item, "external_reference_euid")
                _declared_euid(item, "lineage_euid")
        issues = data.get("graph_issues", [])
        if not isinstance(issues, list):
            raise FederationContractError("graph issues must be a list")
        for issue in issues:
            if (
                not isinstance(issue, Mapping)
                or set(issue) - {"code", "status", "message", "lineage_euid"}
                or not isinstance(issue.get("code"), str)
                or issue["code"] not in RELATIONSHIP_ERROR_MESSAGES
                or issue.get("status") != "not_traversed"
                or issue.get("message") != RELATIONSHIP_ERROR_MESSAGES[issue["code"]]
            ):
                raise FederationContractError("invalid relationship diagnostic")
            if "lineage_euid" in issue:
                exact_euid_key(issue["lineage_euid"])

    @staticmethod
    def _validate_object(
        payload: Mapping[str, Any], service_id: str, euid: str
    ) -> dict[str, Any]:
        item = dict(payload)
        DagV2FederationClient._validate_boundary(item)
        if item.get("service_id") != service_id or item.get("euid") != euid:
            raise FederationContractError(
                "exact object identity does not match request"
            )
        _declared_euid(item)
        if not isinstance(item.get("external_refs", []), list) or not isinstance(
            item.get("external_identifiers", []), list
        ):
            raise FederationContractError("object external projections must be lists")
        return item

    @staticmethod
    def _validate_graph(
        payload: Mapping[str, Any], *, service_id: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        meta = payload.get("meta")
        elements = payload.get("elements")
        if (
            not isinstance(meta, Mapping)
            or meta.get("contract") != "dag:v2"
            or meta.get("service_id") != service_id
            or not isinstance(elements, Mapping)
            or not isinstance(elements.get("nodes"), list)
            or not isinstance(elements.get("edges"), list)
        ):
            raise FederationContractError("graph payload has invalid DAG-v2 envelope")
        by_id: dict[str, dict[str, Any]] = {}
        for raw in elements["nodes"]:
            if not isinstance(raw, Mapping) or not isinstance(raw.get("data"), Mapping):
                raise FederationContractError("graph node must contain data")
            data = dict(raw["data"])
            if data.get("service_id") != service_id:
                raise FederationContractError("graph node service_id mismatch")
            euid = _declared_euid(data)
            if data.get("id") != euid:
                raise FederationContractError("graph node id must equal its EUID")
            try:
                DagV2FederationClient._validate_node_projection(data)
                DagV2FederationClient._validate_boundary(data)
                if data.get("traversal_boundary") is None:
                    data.pop("traversal_boundary", None)
                elif (
                    data["traversal_boundary"]["code"]
                    == "unsupported_external_reference"
                ):
                    data["traversal_boundary"] = {
                        **data["traversal_boundary"],
                        "message": "External reference version is unsupported.",
                    }
            except (FederationContractError, ValueError):
                data = stop_node(data, "invalid_external_projection")
            prior = by_id.get(euid)
            if prior is not None and prior != data:
                data = stop_node(prior, "conflicting_node_response")
            by_id[euid] = data
        nodes = [{"data": data} for data in by_id.values()]
        node_ids = {node["data"]["euid"] for node in nodes}
        boundary_ids = {
            node["data"]["euid"]
            for node in nodes
            if node["data"].get("traversal_boundary")
        }
        edges: list[dict[str, Any]] = []
        for raw in elements["edges"]:
            if not isinstance(raw, Mapping) or not isinstance(raw.get("data"), Mapping):
                raise FederationContractError("graph edge must contain data")
            data = dict(raw["data"])
            if data.get("service_id") != service_id:
                raise FederationContractError("graph edge service_id mismatch")
            source_id, target_id = data.get("source"), data.get("target")
            source = by_id.get(source_id) if isinstance(source_id, str) else None
            if isinstance(source_id, str) and source_id in boundary_ids:
                continue
            if (
                source is None
                or not isinstance(target_id, str)
                or target_id not in node_ids
            ):
                if source is None:
                    source = (
                        by_id.get(target_id) if isinstance(target_id, str) else None
                    )
                if source is not None:
                    add_issue(source, relationship_error("unavailable_endpoint"))
                continue
            try:
                _declared_euid(data)
            except ValueError:
                add_issue(source, relationship_error("invalid_relationship"))
                continue
            data["id"] = data["euid"]
            edges.append({"data": data})
        return nodes, retain_acyclic_edges(nodes, edges)

    async def graph(
        self,
        start: FederatedObjectKey,
        *,
        local_depth: int = 8,
        mode: Literal["strict", "partial"] = "strict",
    ) -> dict[str, Any]:
        """Compose a bounded global graph from exact canonical references."""

        _mode(mode)
        if not isinstance(start, FederatedObjectKey):
            raise ValueError("start must be a FederatedObjectKey")
        if (
            not isinstance(local_depth, int)
            or isinstance(local_depth, bool)
            or local_depth < 0
        ):
            raise ValueError("local_depth must be a non-negative integer")
        self._target(start.service_id)
        semaphore = asyncio.Semaphore(self.limits.concurrency)
        manifest_cache: dict[str, asyncio.Task[dict[str, Any]]] = {}
        nodes: dict[str, dict[str, Any]] = {}
        edges: dict[str, dict[str, Any]] = {}
        conflicted_edges: set[str] = set()
        receipts: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        pending: list[FederatedObjectKey] = [start]
        pending_context: dict[
            FederatedObjectKey, list[tuple[str, Mapping[str, Any]]]
        ] = {}
        visited: set[FederatedObjectKey] = set()
        failed: dict[FederatedObjectKey, str] = {}
        jumps = 0
        truncated_reasons: set[str] = set()

        async def manifest(target: DagServiceTarget) -> dict[str, Any]:
            cached = manifest_cache.get(target.service_id)
            if cached is None:
                cached = asyncio.create_task(self._validated_manifest(target))
                manifest_cache[target.service_id] = cached
            return await cached

        async def fetch(key: FederatedObjectKey):
            target = self._target(key.service_id)
            async with semaphore:
                limits = (await manifest(target))["limits"]
                payload = await self.transport.graph(
                    target,
                    euid=key.euid,
                    depth=min(local_depth, limits["max_depth"]),
                    max_nodes=min(self.limits.max_nodes, limits["max_nodes"]),
                )
                local_nodes, local_edges = self._validate_graph(
                    payload, service_id=key.service_id
                )
                if not any(node["data"]["euid"] == key.euid for node in local_nodes):
                    raise FederationContractError(
                        "graph response does not contain its requested root"
                    )
                meta = payload["meta"]
                revision = _revision(meta.get("graph_revision"))
                reason = meta.get("truncation_reason")
                reasons = set(reason.split("+")) if isinstance(reason, str) else set()
                if (
                    meta.get("truncated") is not bool(reasons)
                    or reasons - {"max_depth", "max_nodes", "max_edges"}
                    or (not reasons and reason is not None)
                ):
                    raise FederationContractError("invalid owner traversal limits")
                retained = prune_stopped_branches(local_nodes, local_edges, key.euid)
                return (*retained, revision, reasons, meta.get("partial") is True)

        def unresolved(
            source_global_id: str,
            ref: Mapping[str, Any],
            *,
            reason: str,
        ) -> None:
            target_service = str(ref.get("target_service_id") or "")
            target_euid = str(ref.get("target_object_euid") or "")
            edges.pop(f"bridge::{source_global_id}::{ref.get('lineage_euid')}", None)
            digest = hashlib.sha256(
                json.dumps(
                    [source_global_id, target_service, target_euid, reason],
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()[:24]
            boundary_id = f"unresolved::{digest}"
            if boundary_id not in nodes and len(nodes) >= self.limits.max_nodes:
                truncated_reasons.add("max_nodes")
                return
            nodes.setdefault(
                boundary_id,
                {
                    "data": {
                        "id": boundary_id,
                        "global_id": boundary_id,
                        "record_type": "unresolved_external_boundary",
                        "target_service_id": target_service,
                        "reason": reason,
                    }
                },
            )
            lineage_euid = str(ref.get("lineage_euid") or "")
            bridge_id = f"bridge::{source_global_id}::{lineage_euid}"
            edges[bridge_id] = {
                "data": {
                    "id": bridge_id,
                    "source": source_global_id,
                    "target": boundary_id,
                    "edge_kind": "external_reference_unresolved",
                    "source_service_id": source_global_id.partition("::")[0],
                    **{k: v for k, v in ref.items() if k in _BRIDGE_EVIDENCE},
                }
            }

        try:
            async with asyncio.timeout(self.limits.deadline_seconds):
                while pending:
                    batch = sorted(set(pending) - visited)
                    pending = []
                    if not batch:
                        break
                    visited.update(batch)
                    outcomes = await asyncio.gather(
                        *(fetch(key) for key in batch), return_exceptions=True
                    )
                    for key, outcome in zip(batch, outcomes, strict=True):
                        if isinstance(outcome, BaseException):
                            if not isinstance(outcome, Exception):
                                raise outcome
                            receipt = _failure(key.service_id, "graph", outcome)
                            receipts.append(receipt)
                            if key == start:
                                raise FederationOperationError(
                                    f"starting service failed: {receipt['coverage']}"
                                ) from None
                            if mode == "strict":
                                raise FederationOperationError(
                                    f"required owner graph failed on {key.service_id}"
                                ) from None
                            warnings.append(receipt)
                            failed[key] = receipt["coverage"]
                            for source_global_id, ref in pending_context.get(key, []):
                                unresolved(
                                    source_global_id,
                                    ref,
                                    reason=receipt["coverage"],
                                )
                            continue
                        visited.add(key)
                        remote_nodes, remote_edges, revision, reasons, partial = outcome
                        truncated_reasons.update(reasons)
                        root_node = next(
                            row["data"]
                            for row in remote_nodes
                            if row["data"]["euid"] == key.euid
                        )
                        if partial and not any(
                            n["data"].get("traversal_boundary")
                            or n["data"].get("graph_issues")
                            for n in remote_nodes
                        ):
                            warnings.append(
                                {
                                    "service_id": key.service_id,
                                    "operation": "graph",
                                    "status": "not_traversed",
                                    "coverage": "blocked",
                                }
                            )
                        receipts.append(
                            _success(
                                key.service_id,
                                "graph",
                                root_euid=key.euid,
                                owner_revision=revision,
                                **(
                                    {"root_revision": root_node["record_revision"]}
                                    if "record_revision" in root_node
                                    else {}
                                ),
                                coverage="truncated" if reasons else "complete",
                                truncated_reasons=sorted(reasons),
                                node_count=len(remote_nodes),
                                edge_count=len(remote_edges),
                            )
                        )
                        for remote in remote_nodes:
                            data = dict(remote["data"])
                            global_id = f"{key.service_id}::{data['euid']}"
                            namespaced = {
                                "data": {
                                    **data,
                                    "id": global_id,
                                    "global_id": global_id,
                                }
                            }
                            prior = nodes.get(global_id)
                            if prior is not None and prior != namespaced:
                                namespaced = {
                                    "data": stop_node(
                                        prior["data"], "conflicting_node_response"
                                    )
                                }
                                data = namespaced["data"]
                            if len(nodes) >= self.limits.max_nodes and prior is None:
                                truncated_reasons.add("max_nodes")
                                continue
                            nodes[global_id] = namespaced
                            if (prior is None or prior != namespaced) and data.get(
                                "traversal_boundary"
                            ):
                                boundary = data["traversal_boundary"]
                                warnings.append(
                                    {
                                        "service_id": key.service_id,
                                        "operation": "graph",
                                        "status": "not_traversed",
                                        "euid": data["euid"],
                                        "reason": boundary["code"],
                                        "coverage": "blocked",
                                    }
                                )
                            visited.add(
                                FederatedObjectKey(key.service_id, str(data["euid"]))
                            )

                        for remote in remote_edges:
                            data = dict(remote["data"])
                            edge_id = f"{key.service_id}::{data['euid']}"
                            namespaced = {
                                "data": {
                                    **data,
                                    "id": edge_id,
                                    "global_id": edge_id,
                                    "source": f"{key.service_id}::{data['source']}",
                                    "target": f"{key.service_id}::{data['target']}",
                                }
                            }
                            prior = edges.get(edge_id)
                            if prior is not None and prior != namespaced:
                                edges.pop(edge_id)
                                conflicted_edges.add(edge_id)
                                for source_id in {
                                    prior["data"]["source"],
                                    namespaced["data"]["source"],
                                }:
                                    if source_id in nodes:
                                        add_issue(
                                            nodes[source_id]["data"],
                                            relationship_error(
                                                "conflicting_relationship", data["euid"]
                                            ),
                                        )
                            if edge_id not in conflicted_edges:
                                edges[edge_id] = namespaced

                        for remote in remote_nodes:
                            data = remote["data"]
                            source_global_id = f"{key.service_id}::{data['euid']}"
                            if source_global_id not in nodes or nodes[source_global_id][
                                "data"
                            ].get("traversal_boundary"):
                                continue
                            for identifier in data.get("external_identifiers", []):
                                if not isinstance(identifier, Mapping):
                                    raise FederationContractError(
                                        "opaque identifier projection must be an object"
                                    )
                                unsupported = (
                                    set(identifier) - _OPAQUE_IDENTIFIER_FIELDS
                                )
                                if unsupported:
                                    raise FederationContractError(
                                        "opaque identifier projection has unsupported "
                                        "field(s): " + ", ".join(sorted(unsupported))
                                    )
                                projected_identifier = {
                                    key: identifier[key]
                                    for key in _OPAQUE_IDENTIFIER_FIELDS
                                    if key in identifier
                                }
                                digest = hashlib.sha256(
                                    json.dumps(
                                        [
                                            source_global_id,
                                            projected_identifier.get("namespace"),
                                            projected_identifier.get("kind"),
                                            projected_identifier.get("value"),
                                            projected_identifier.get("lineage_euid"),
                                        ],
                                        sort_keys=False,
                                        separators=(",", ":"),
                                    ).encode("utf-8")
                                ).hexdigest()[:24]
                                opaque_id = f"opaque::{digest}"
                                if len(nodes) < self.limits.max_nodes:
                                    nodes.setdefault(
                                        opaque_id,
                                        {
                                            "data": {
                                                "id": opaque_id,
                                                "global_id": opaque_id,
                                                "record_type": "external_identifier",
                                                **projected_identifier,
                                                "expandable": False,
                                            }
                                        },
                                    )
                                    edge_id = f"opaque-bridge::{source_global_id}::{projected_identifier.get('lineage_euid')}"
                                    edges[edge_id] = {
                                        "data": {
                                            "id": edge_id,
                                            "source": source_global_id,
                                            "target": opaque_id,
                                            "edge_kind": "external_identifier",
                                            "source_service_id": key.service_id,
                                            **{
                                                k: v
                                                for k, v in projected_identifier.items()
                                                if k in _BRIDGE_EVIDENCE
                                            },
                                        }
                                    }
                                else:
                                    truncated_reasons.add("max_nodes")

                            for ref in data.get("external_refs", []):
                                if not isinstance(ref, Mapping):
                                    raise FederationContractError(
                                        "external reference projection must be an object"
                                    )
                                target_service = str(ref.get("target_service_id") or "")
                                target_euid = str(ref.get("target_object_euid") or "")
                                target_key = FederatedObjectKey(
                                    target_service, target_euid
                                )
                                target_global_id = target_key.global_id
                                if target_key in failed:
                                    unresolved(
                                        source_global_id,
                                        ref,
                                        reason=failed[target_key],
                                    )
                                    continue
                                edge_id = f"bridge::{source_global_id}::{ref.get('lineage_euid')}"
                                edges[edge_id] = {
                                    "data": {
                                        "id": edge_id,
                                        "source": source_global_id,
                                        "target": target_global_id,
                                        "edge_kind": "external_reference",
                                        **dict(ref),
                                        "source_service_id": key.service_id,
                                    }
                                }
                                if target_key in visited or target_key in pending:
                                    pending_context.setdefault(target_key, []).append(
                                        (source_global_id, ref)
                                    )
                                    continue
                                if jumps >= self.limits.max_external_jumps:
                                    truncated_reasons.add("max_external_jumps")
                                    receipts.append(
                                        {
                                            "service_id": target_service,
                                            "operation": "external_jump",
                                            "status": "not_traversed",
                                            "coverage": "truncated",
                                            "truncated_reasons": ["max_external_jumps"],
                                        }
                                    )
                                    unresolved(
                                        source_global_id,
                                        ref,
                                        reason="max_external_jumps",
                                    )
                                    continue
                                jumps += 1
                                pending.append(target_key)
                                pending_context.setdefault(target_key, []).append(
                                    (source_global_id, ref)
                                )
        except TimeoutError as exc:
            if start.global_id not in nodes or mode == "strict":
                raise FederationOperationError(
                    "federated graph deadline exceeded"
                ) from exc
            truncated_reasons.add("deadline")
            for key, contexts in pending_context.items():
                if key.global_id not in nodes and key not in failed:
                    receipt = _failure(key.service_id, "graph", exc)
                    receipts.append(receipt)
                    warnings.append(receipt)
                    for source_global_id, ref in contexts:
                        unresolved(
                            source_global_id, ref, reason="graph_deadline_exceeded"
                        )

        for key, contexts in pending_context.items():
            if key.global_id not in nodes:
                continue
            endpoint = nodes[key.global_id]["data"]
            for _, ref in contexts:
                if (
                    endpoint["euid_spec_version"] != ref["target_euid_spec_version"]
                    or ref.get("target_tenant_id") is not None
                    and ref["target_tenant_id"] != endpoint.get("tenant_id")
                ):
                    raise FederationContractError("conflicting external target binding")

        # Each owner must still publish acyclic lineage. Cross-service reference
        # assertions can legitimately be reciprocal, so retain their evidence as
        # a non-expanding boundary when the bridge would close a directed cycle.
        # Projection/merge failures are leaf boundaries even when another
        # fetched neighborhood had already included their descendants.
        retained_nodes, retained_edges = prune_stopped_branches(
            list(nodes.values()), list(edges.values()), start.global_id
        )
        nodes = {node["data"]["id"]: node for node in retained_nodes}
        edges = {edge["data"]["id"]: edge for edge in retained_edges}
        local_edges = {
            key: edge
            for key, edge in edges.items()
            if edge["data"].get("edge_kind") != "external_reference"
        }
        accepted_local = {
            edge["data"]["id"]: edge
            for edge in retain_acyclic_edges(
                list(nodes.values()), list(local_edges.values())
            )
        }
        for edge_id in local_edges.keys() - accepted_local.keys():
            edges.pop(edge_id)
        local_edges = accepted_local
        adjacency: dict[str, set[str]] = {key: set() for key in nodes}
        for edge in local_edges.values():
            data = edge["data"]
            if data["source"] in nodes and data["target"] in nodes:
                adjacency[data["source"]].add(data["target"])

        def reaches(start_id: str, target_id: str) -> bool:
            pending_ids = [start_id]
            seen: set[str] = set()
            while pending_ids:
                node_id = pending_ids.pop()
                if node_id == target_id:
                    return True
                if node_id not in seen:
                    seen.add(node_id)
                    pending_ids.extend(adjacency.get(node_id, ()))
            return False

        cycle_blocks = 0
        for edge_id, edge in sorted(list(edges.items())):
            data = edge["data"]
            if data.get("edge_kind") != "external_reference":
                continue
            source_id, target_id = data["source"], data["target"]
            if source_id not in nodes or target_id not in nodes:
                continue
            if reaches(target_id, source_id):
                del edges[edge_id]
                cycle_blocks += 1
                unresolved(source_id, data, reason="external_reference_cycle_blocked")
                warnings.append(
                    {
                        "service_id": data["target_service_id"],
                        "operation": "external_jump",
                        "status": "cycle_blocked",
                        "message": "Return reference retained without cyclic expansion",
                        "source": source_id,
                        "target": target_id,
                        "lineage_euid": data.get("lineage_euid"),
                    }
                )
            else:
                adjacency[source_id].add(target_id)

        complete_edges = {
            edge_id: edge
            for edge_id, edge in edges.items()
            if edge["data"]["source"] in nodes and edge["data"]["target"] in nodes
        }
        if len(complete_edges) != len(edges):
            truncated_reasons.add("max_nodes")
        _assert_global_acyclic(nodes, complete_edges)
        for node in nodes.values():
            for issue in node["data"].get("graph_issues", []):
                warnings.append(
                    {
                        "service_id": node["data"]["service_id"],
                        "euid": node["data"]["euid"],
                        "operation": "graph",
                        **issue,
                    }
                )
        if warnings and mode == "strict":
            raise FederationOperationError("incomplete owner graph in strict mode")
        return {
            "coverage": _coverage(receipts, warnings, truncated_reasons),
            "elements": {
                "nodes": [nodes[key] for key in sorted(nodes)],
                "edges": [complete_edges[key] for key in sorted(complete_edges)],
            },
            "receipts": receipts,
            "warnings": warnings,
            "meta": {
                "contract": "tapdb.federation:v1",
                "start": start.global_id,
                "mode": mode,
                "external_jumps": jumps,
                "cycle_blocks": cycle_blocks,
                "unsupported_external_references": sum(
                    node["data"].get("traversal_boundary", {}).get("code")
                    == "unsupported_external_reference"
                    for node in nodes.values()
                ),
                "node_errors": sum(
                    node["data"].get("traversal_boundary", {}).get("code")
                    in NODE_ERROR_MESSAGES
                    for node in nodes.values()
                ),
                "blocked_relationships": sum(
                    len(node["data"].get("graph_issues", [])) for node in nodes.values()
                ),
                "partial": bool(warnings),
                "truncated": bool(truncated_reasons),
                "truncation_reason": "+".join(sorted(truncated_reasons)) or None,
                "limits": asdict(self.limits),
            },
        }


__all__ = [
    "DagServiceTarget",
    "DagV2FederationClient",
    "DagV2Transport",
    "FederatedObjectKey",
    "FederationContractError",
    "FederationLimits",
    "FederationOperationError",
    "ReverseReferenceRequest",
    "ReverseTransport",
    "StaleContinuationError",
]
