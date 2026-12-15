"""DAG v2 service identity and capability contract shared by core and web."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any

DAG_V2_CONTRACT = "dag:v2"
DAG_V2_EXTENSION = "tapdb.dag_v2"
_SERVICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class DagV2EligibilityReason(str, Enum):
    """Stable diagnostics for local mounting and fleet admission."""

    MISSING_CONFIG = "missing_config"
    INVALID_CONFIG = "invalid_config"
    SERVICE_IDENTITY_MISMATCH = "service_identity_mismatch"
    AUTH_REQUIRED = "auth_required"
    INVALID_LIMITS = "invalid_limits"
    MOUNT_UNAVAILABLE = "mount_unavailable"
    VERSION_MISMATCH = "version_mismatch"
    MISSING_MANIFEST = "missing_manifest"


@dataclass(frozen=True)
class DagV2Limits:
    """Positive service-owned bounds for every DAG v2 query."""

    max_depth: int
    max_nodes: int
    max_search_page_size: int

    def __post_init__(self) -> None:
        values = {
            "max_depth": self.max_depth,
            "max_nodes": self.max_nodes,
            "max_search_page_size": self.max_search_page_size,
        }
        for name, value in values.items():
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.max_depth > 32:
            raise ValueError("max_depth must be <= 32")
        if self.max_nodes > 10_000:
            raise ValueError("max_nodes must be <= 10000")
        if self.max_search_page_size > 100:
            raise ValueError("max_search_page_size must be <= 100")


@dataclass(frozen=True)
class DagV2Manifest:
    """Immutable self-advertisement emitted only after a successful mount."""

    extension: str
    contract: str
    service_id: str
    display_name: str
    eligible: bool
    endpoints: tuple[dict[str, str], ...]
    features: dict[str, bool]
    limits: DagV2Limits
    manifest_revision: str

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["endpoints"] = [dict(item) for item in self.endpoints]
        return payload


@dataclass(frozen=True)
class DagV2MountResult:
    """Atomic mount outcome; failures never carry an advertisement."""

    mounted: bool
    manifest: DagV2Manifest | None
    advertisement: dict[str, Any] | None
    reason: DagV2EligibilityReason | None
    diagnostic: str | None


def _require_exact_service_id(value: str) -> str:
    text = str(value or "")
    if text != text.strip() or not text or len(text) > 128:
        raise ValueError("service_id must be exact, non-empty, and <= 128 characters")
    if _SERVICE_ID_RE.fullmatch(text) is None:
        raise ValueError(
            "service_id must start with an alphanumeric character and contain "
            "only alphanumerics, '.', '_' or '-'"
        )
    return text


def _require_display_name(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("display_name must be a string")
    text = value
    if text != text.strip() or not text or len(text) > 128:
        raise ValueError("display_name must be exact, non-empty, and <= 128 characters")
    if any(ord(character) < 32 or ord(character) == 127 for character in text):
        raise ValueError("display_name must not contain control characters")
    return text


def _manifest_for(
    *, service_id: str, display_name: str, limits: DagV2Limits
) -> DagV2Manifest:
    endpoints = (
        {"kind": "dag_exact_lookup", "path": "/api/dag/v2/object/{euid}"},
        {"kind": "dag_native_graph", "path": "/api/dag/v2/data"},
        {"kind": "dag_object_search", "path": "/api/dag/v2/search"},
    )
    features = {
        "typed_external_references": True,
        "typed_external_identifiers": True,
        "external_reference_search": True,
        "typed_graph_presentation": True,
        "snapshot_metadata": True,
        "outbound_fetch": False,
    }
    revision_input = {
        "extension": DAG_V2_EXTENSION,
        "contract": DAG_V2_CONTRACT,
        "service_id": service_id,
        "display_name": display_name,
        "endpoints": endpoints,
        "features": features,
        "limits": asdict(limits),
    }
    revision = hashlib.sha256(
        json.dumps(revision_input, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    return DagV2Manifest(
        extension=DAG_V2_EXTENSION,
        contract=DAG_V2_CONTRACT,
        service_id=service_id,
        display_name=display_name,
        eligible=True,
        endpoints=endpoints,
        features=features,
        limits=limits,
        manifest_revision=revision,
    )


def validate_dag_v2_manifest(
    payload: dict[str, Any] | None,
    *,
    expected_service_id: str,
) -> DagV2EligibilityReason | None:
    """Validate one fetched manifest against an exact fleet registration ID."""

    try:
        exact_expected_service_id = _require_exact_service_id(expected_service_id)
    except ValueError:
        return DagV2EligibilityReason.SERVICE_IDENTITY_MISMATCH
    if not isinstance(payload, dict):
        return DagV2EligibilityReason.MISSING_MANIFEST
    if (
        payload.get("extension") != DAG_V2_EXTENSION
        or payload.get("contract") != DAG_V2_CONTRACT
    ):
        return DagV2EligibilityReason.VERSION_MISMATCH
    if payload.get("service_id") != exact_expected_service_id:
        return DagV2EligibilityReason.SERVICE_IDENTITY_MISMATCH
    if payload.get("eligible") is not True:
        return DagV2EligibilityReason.MOUNT_UNAVAILABLE
    endpoints = payload.get("endpoints")
    expected_endpoints = {
        "dag_exact_lookup": "/api/dag/v2/object/{euid}",
        "dag_native_graph": "/api/dag/v2/data",
        "dag_object_search": "/api/dag/v2/search",
    }
    if not isinstance(endpoints, list) or len(endpoints) != len(expected_endpoints):
        return DagV2EligibilityReason.VERSION_MISMATCH
    actual_endpoints = {
        str(item.get("kind")): item.get("path")
        for item in endpoints
        if isinstance(item, dict)
    }
    if (
        len(actual_endpoints) != len(endpoints)
        or actual_endpoints != expected_endpoints
    ):
        return DagV2EligibilityReason.VERSION_MISMATCH
    limits = payload.get("limits")
    if not isinstance(limits, dict):
        return DagV2EligibilityReason.INVALID_LIMITS
    try:
        resolved_limits = DagV2Limits(**limits)
    except (TypeError, ValueError):
        return DagV2EligibilityReason.INVALID_LIMITS
    display_name = payload.get("display_name")
    try:
        exact_display_name = _require_display_name(display_name)
    except ValueError:
        return DagV2EligibilityReason.VERSION_MISMATCH
    expected = _manifest_for(
        service_id=exact_expected_service_id,
        display_name=exact_display_name,
        limits=resolved_limits,
    ).to_dict()
    if payload.get("features") != expected["features"]:
        return DagV2EligibilityReason.VERSION_MISMATCH
    if payload.get("manifest_revision") != expected["manifest_revision"]:
        return DagV2EligibilityReason.VERSION_MISMATCH
    return None
