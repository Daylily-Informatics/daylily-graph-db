"""Distribution and decision arithmetic on aggregate-safe timing records."""

from collections import Counter, defaultdict
from math import ceil, isfinite
from statistics import fmean

from pydantic import BaseModel, ConfigDict, Field


def distribution(values: list[float]) -> dict:
    if not values:
        return {"n": 0, "status": "unmeasured"}
    ordered = sorted(values)
    n = len(ordered)
    return {
        "n": n, "mean_ms": fmean(values),
        "p50_ms": ordered[ceil(0.5 * n) - 1],
        "p95_ms": ordered[ceil(0.95 * n) - 1],
    }


def summarize(samples: list[dict]) -> dict:
    groups = defaultdict(list)
    states = defaultdict(Counter)
    for sample in samples:
        key = sample["workload"]
        state = sample["status"]
        states[key][state] += 1
        if state in {"complete", "ids_only", "committed", "built"}:
            groups[key].append(sample["elapsed_ms"])
    return {
        name: {"outcomes": dict(states[name]), **distribution(groups[name])}
        for name in sorted(states)
    }


def threshold(fixed: float, demand: float, projected: float) -> dict:
    """Minimum whole reads per period to cover additional non-read work."""
    if not all(isfinite(v) and v >= 0 for v in (fixed, demand, projected)):
        raise ValueError("Expected nonnegative finite amounts in the same units")
    saving = demand - projected
    if saving <= 0:
        return {"status": "no_positive_read_saving", "saving_per_read": saving}
    return {
        "status": "modeled", "saving_per_read": saving,
        "extra_per_period": fixed, "reads_per_period": ceil(fixed / saving),
    }


class USD(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)

    extra_fixed_usd: float = Field(ge=0)
    extra_per_build_usd: float = Field(ge=0)
    extra_per_correction_usd: float = Field(ge=0)
    demand_per_read_usd: float = Field(ge=0)
    projected_per_read_usd: float = Field(ge=0)


class Scenario(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)

    period: str = Field(min_length=1)
    impact_share: float = Field(ge=0, le=1)
    full_builds: int = Field(ge=0)
    corrections: int = Field(ge=0)
    usd: USD | None = None


def decision(demand: dict, projection: dict, scenario: Scenario) -> dict:
    """Compare matched complete-answer cells without combining backend samples."""
    if demand["arm"] not in {"semantic", "fixed"} or projection["arm"] != "projection":
        raise ValueError("Only PostgreSQL demand and projection proof runs are eligible")
    result = {
        "scenario": scenario.model_dump(),
        "demand_arm": demand["arm"],
        "time_ms": {"status": "unmeasured"},
        "cost_usd": {"status": "unmeasured"},
    }
    for report in (demand, projection):
        if report.get("status") == "unmeasured" or "interrupted" in report:
            result["reason"] = report.get("reason", "Interrupted measurement")
            return result
        if (
            report.get("format") != "tapdb.semantic-evaluation/v2"
            or report["conditions"].get("workload") != "proof"
            or report["conditions"].get("protocol") != "separate-proof-and-id-series/v1"
        ):
            raise ValueError("Only separate proof-series measurements are eligible")
    if demand["conditions"] != projection["conditions"]:
        raise ValueError("Choose matched revision, environment, batch, policy and workload")
    for report in (demand, projection):
        if any(row["status"] not in {
            "complete", "ids_only", "committed", "built", "no_visible_delta",
        } for row in report["samples"]):
            result["reason"] = "Incomplete, stale or incorrect answer"
            return result
    a, b = demand["summary"], projection["summary"]
    required = ["impact", "provenance", "first_current", "final_current"]
    rebuilds = ["initial_build", "first_rebuild", "final_rebuild"]
    if (
        any("mean_ms" not in table.get(name, {}) for table in (a, b) for name in required)
        or any("mean_ms" not in b.get(name, {}) for name in rebuilds)
    ):
        result["reason"] = "Both visible correction transitions and complete reads are required"
        return result

    def weighted(table):
        return (scenario.impact_share * table["impact"]["mean_ms"]
                + (1 - scenario.impact_share) * table["provenance"]["mean_ms"])

    overhead = (
        scenario.full_builds * b["initial_build"]["mean_ms"]
        + scenario.corrections * fmean(
            b[name]["mean_ms"] for name in ("first_rebuild", "final_rebuild")
        )
    )
    result["time_ms"] = threshold(overhead, weighted(a), weighted(b))
    costs = scenario.usd
    if costs is not None:
        fixed = (
            costs.extra_fixed_usd
            + scenario.full_builds * costs.extra_per_build_usd
            + scenario.corrections * costs.extra_per_correction_usd
        )
        result["cost_usd"] = threshold(
            fixed, costs.demand_per_read_usd, costs.projected_per_read_usd,
        )
    return result
