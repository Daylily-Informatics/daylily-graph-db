"""DAG-v2 completeness for new samples only. Never rescore aggregate history."""

from collections import Counter

from .analysis import percentiles

DAG_SCORING = "dag-v2/2"
_LIMITS = {"max_nodes", "max_edges", "max_depth"}
_BOUNDARIES = (
    "node_errors",
    "blocked_relationships",
    "unsupported_external_references",
)
_WARNING_CODES = {
    "invalid_node_contract",
    "invalid_external_reference",
    "invalid_node_presentation",
    "invalid_external_projection",
    "conflicting_node_response",
    "invalid_relationship",
    "unavailable_endpoint",
    "local_cycle_blocked",
    "conflicting_relationship",
    "unsupported_external_reference",
}


def graph_score(doc):
    """Count each response once and each public reason at most once per response."""
    meta = doc["meta"]
    reasons = set()
    if meta["partial"]:
        reasons.update(key for key in _BOUNDARIES if meta.get(key))
        reasons.update(
            warning["code"]
            for warning in doc["warnings"]
            if warning.get("code") in _WARNING_CODES
        )
        if not reasons:
            reasons.add("partial")
    if meta["truncated"]:
        limits = set((meta.get("truncation_reason") or "").split("+"))
        reasons.update(limits & _LIMITS)
        if limits - _LIMITS:
            reasons.add("truncated")
    return {
        "partial": int(meta["partial"] or meta["truncated"]),
        "partial_reasons": sorted(reasons),
    }


def latency_summary(samples):
    """Separate successful diagnostics by completeness, including all-partial cells."""
    reasons = Counter()
    complete, partial = [], []
    for sample in samples:
        if sample["partial"]:
            reasons.update(sample["partial_reasons"])
            partial.append(sample["total_ms"])
        else:
            complete.append(sample["total_ms"])
    metrics = {
        "complete": len(complete),
        "partial": len(partial),
        "partial_reasons": dict(reasons),
    }
    for label, values in (("complete", complete), ("partial", partial)):
        for p, value in zip((50, 95, 99), percentiles(values)):
            metrics[f"{label}_p{p}_ms"] = value
    return metrics
