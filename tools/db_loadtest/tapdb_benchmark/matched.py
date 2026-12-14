"""Offline paired W-1 upgrade comparison, independent of leaderboard ranks."""

import argparse
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median

from . import leaderboard, report

WORK = "W-1/typed"
P95_MS = 39.77
P99_MS = 49.52
PROTOCOL = {
    "size": 10000,
    "work": [WORK],
    "clients": [16],
    "offset": 765,
    "telemetry": "postgres",
    "warm": 60,
    "seconds": 300,
}


def _trial(doc):
    """Use the existing measured window, never the sweep peak or minute bins."""
    stages = doc["result"]["stages"]
    if len(stages) != 1 or len(stages[0]["intervals"]) != 1:
        raise ValueError("Select a single closed measurement, not a sweep")
    s = stages[0]
    row = report.point(doc, s, s["intervals"][0], 1)
    status = leaderboard.disposition(doc, s, row)
    if status != "Eligible" or "total_p99" not in row:
        raise ValueError(f"{doc['run']} has no complete comparison window ({status})")
    if (
        doc["parameters"] != PROTOCOL
        or doc["pool"] != 16
        or doc["pool_overflow"] != 0
        or (s["threads"], s["tier"], s["offset"], s["sequence_start"], s["telemetry"])
        != (16, 10000, 765, 0, "postgres")
        or s["seconds"] != PROTOCOL["seconds"]
        or ("driver_processes" in s and s["driver_processes"] != 1)
        or ("driver_clients" in s and s["driver_clients"] != [16])
        or ("observer_connections" in s and s["observer_connections"] != 1)
    ):
        raise ValueError(f"{doc['run']} does not match the W-1 single-driver protocol")
    return {
        "run": doc["run"],
        "configuration_link": f"leaderboard.html#{doc['run']}-{s['number']}-1",
        "started_utc": s["started_utc"],
        "package": doc["versions"]["daylily-tapdb"],
        "revision": doc["revision"],
        "release_tag": doc.get("release_tag"),
        "release_commit": doc.get("release_commit"),
        "kit_revision": doc["kit_revision"],
        "useful": row["useful"],
        "reads_per_s": row["useful"] / row["seconds"],
        "p95_ms": row["total_p95"],
        "p99_ms": row["total_p99"],
    }


def _same(first, second, keys):
    for key in keys:
        if key not in second or first[key] != second[key]:
            raise ValueError(f"Matched runs differ in {key}")


def _identity(trial):
    commit = trial["release_commit"]
    if trial["release_tag"] is not None:
        if trial["package"] != trial["release_tag"] or trial["revision"] not in (
            trial["release_tag"],
            commit,
        ):
            raise ValueError("Inconsistent installed release")
    else:
        if commit is not None:
            raise ValueError("An untagged build cannot claim a release commit")
        commit = trial["revision"]
    if not re.fullmatch("[0-9a-f]{40}", commit or ""):
        raise ValueError("Supply the full candidate commit or exact release provenance")
    return trial["package"], trial["release_tag"], commit


def _dependencies(doc):
    return {k: v for k, v in doc["versions"].items() if k != "daylily-tapdb"}


def compare(historical, pairs):
    """Keep an absolute historical target and a contemporaneous median ratio."""
    if len(pairs) != 3:
        raise ValueError("Supply three baseline/candidate pairs")
    reference = _trial(historical)
    baseline = _identity(reference)
    if baseline[:2] != ("16.0.0", "16.0.0"):
        raise ValueError("Expected the tagged 16.0.0 historical reference")
    control = pairs[0][0]
    dependencies = _dependencies(control)
    if not re.fullmatch("[0-9a-f]{40}", control.get("kit_revision") or ""):
        raise ValueError("Specify the full kit revision for the six matched trials")
    target = 2 * reference["useful"]
    seen = {reference["run"]}
    end = None
    rows = []
    candidate = None
    for i, pair in enumerate(pairs, 1):
        release, change = map(_trial, pair)
        if _identity(release) != baseline:
            raise ValueError("Baseline release differs from the historical reference")
        identity = _identity(change)
        if identity[2] == baseline[2] or (candidate and candidate != identity):
            raise ValueError("Use the same distinct candidate for all three pairs")
        candidate = identity
        for doc in pair:
            # The historical kit predates a few environment fields. All six
            # live trials must agree on every current field and kit revision.
            _same(
                historical,
                doc,
                ("format", "backend", "python", "schema_revision", "issuance_version"),
            )
            _same(
                historical["environment"], doc["environment"], historical["environment"]
            )
            _same(
                historical["versions"],
                doc["versions"],
                historical["versions"].keys() - {"daylily-tapdb"},
            )
            _same(control, doc, ("environment", "tool_version", "kit_revision"))
            if control.get("selector_index") != doc.get("selector_index"):
                raise ValueError("Matched runs differ in selector index")
            if _dependencies(doc) != dependencies:
                raise ValueError("Matched runs differ in installed dependencies")
        order = (change, release) if i == 2 else (release, change)
        for trial in order:
            if trial["run"] in seen:
                raise ValueError("Duplicate run in matched comparison")
            seen.add(trial["run"])
            start = datetime.fromisoformat(trial["started_utc"])
            if start.tzinfo is None or (end and start < end):
                raise ValueError(
                    "Expected distinct, sequential AB / BA / AB trial windows in UTC"
                )
            end = start + timedelta(seconds=PROTOCOL["warm"] + PROTOCOL["seconds"])
        rows.append(
            {
                "pair": i,
                "first": "candidate" if i == 2 else "baseline",
                "baseline": release,
                "candidate": change,
                "ratio": change["useful"] / release["useful"],
                "historical_ratio": change["useful"] / reference["useful"],
                "meets_objective": change["useful"] >= target
                and change["p95_ms"] <= P95_MS
                and change["p99_ms"] <= P99_MS,
            }
        )
    ratio = median(r["ratio"] for r in rows)
    return {
        "historical": reference,
        "target": {"useful": target, "p95_ms": P95_MS, "p99_ms": P99_MS},
        "pairs": rows,
        "median_paired_ratio": ratio,
        "median_at_least_2x": ratio >= 2,
    }


def render(result):
    fmt = report.fmt

    def linked(trial):
        return (
            f"<a href='{fmt(trial['configuration_link'])}'>"
            f"{fmt(trial['revision'])} · {fmt(trial['run'])}</a>"
        )

    header = result["historical"]
    target = result["target"]
    rows = []
    for row in result["pairs"]:
        a, b = row["baseline"], row["candidate"]
        rows.append(
            [
                fmt(v)
                for v in (
                    row["pair"],
                    row["first"],
                    a["reads_per_s"],
                    b["reads_per_s"],
                    row["ratio"],
                    row["historical_ratio"],
                    b["useful"],
                    b["p95_ms"],
                    b["p99_ms"],
                    row["meets_objective"],
                )
            ]
            + [linked(a), linked(b)]
        )
    return (
        "<h2>Single-process application upgrade</h2>"
        f"<p>Median paired throughput ratio <strong>{fmt(result['median_paired_ratio'])}×</strong>."
        f" Median reached 2× against paired baselines · {fmt(result['median_at_least_2x'])}.</p>"
        f"<p>Reference {linked(header)} completed {fmt(header['useful'])} reads."
        f" Each candidate is shown against {fmt(target['useful'])} completions in 300 s,"
        f" p95 ≤ {P95_MS} ms and p99 ≤ {P99_MS} ms.</p>"
        + report.table(
            [
                "Pair",
                "First",
                "Baseline reads/s",
                "Candidate reads/s",
                "Paired ratio (×)",
                "Historical ratio (×)",
                "Candidate reads",
                "p95 (ms)",
                "p99 (ms)",
                "Historical target met",
                "Baseline run",
                "Candidate run",
            ],
            rows,
        )
        + "<p><a href='matched.json'>Download comparison</a> · "
        "<a href='configurations.json'>Conditions by run ID</a></p>"
    )


def matched_cli(argv):
    parser = argparse.ArgumentParser(
        prog="python -m tapdb_benchmark matched",
        description="Compare three alternating W-1/typed pairs with a historical baseline offline.",
    )
    parser.add_argument("--historical", type=Path, required=True)
    parser.add_argument("--historical-run", required=True)
    parser.add_argument(
        "--pair",
        nargs=2,
        type=Path,
        action="append",
        metavar=("BASELINE", "CANDIDATE"),
        required=True,
    )
    parser.add_argument("--dest", type=Path, required=True)
    args = parser.parse_args(argv)

    def read(path):
        return json.loads(path.read_text(encoding="utf-8"))

    docs = read(args.historical)
    references = [
        d
        for d in (docs if isinstance(docs, list) else [docs])
        if d["run"] == args.historical_run
    ]
    if len(references) != 1:
        parser.error("Select one historical run by ID")
    pairs = [(read(a), read(b)) for a, b in args.pair]
    result = compare(references[0], pairs)
    report.export(
        references + [doc for pair in pairs for doc in pair],
        args.dest,
        "Matched TapDB upgrade",
        summary=render(result),
    )
    output = args.dest / "matched.json"
    output.write_text(
        json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    print(f"Matched comparison {output}")
    return 0
