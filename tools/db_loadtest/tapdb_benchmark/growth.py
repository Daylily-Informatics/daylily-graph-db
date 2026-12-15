"""Offline comparison of closed reads at successive native dataset sizes."""

import argparse
import json
from collections import defaultdict
from html import escape
from pathlib import Path

from . import analysis, report

SIZES = (10_000, 100_000, 1_000_000, 10_000_000, 100_000_000)
WORK = {
    "W-1/typed": "Typed lookup",
    "W-2/exact": "Exact search",
    "W-3/8/32": "Eight-child graph, depth 32",
    "W-2/rare": "Rare-text search",
}
CONDITIONS = (
    "format",
    "backend",
    "environment",
    "revision",
    "kit_revision",
    "schema_revision",
    "tool_version",
    "python",
    "versions",
    "issuance_version",
    "pool",
    "pool_overflow",
)


def _measurement(doc):
    params = doc["parameters"]
    (stage,) = doc["result"]["stages"]
    (interval,) = stage["intervals"]
    row = report.point(doc, stage, interval, 1)
    if (
        row["mode"] != "closed"
        or row["work"] not in WORK
        or row["tier"] not in SIZES
        or params["work"] != [row["work"]]
        or params["size"] != row["tier"]
        or params["clients"] != [row["clients"]]
        or len(interval["halves"]) != 2
    ):
        raise ValueError(f"Expected one growth measurement for {doc['run']}")
    # A tier change is the only independent variable within a workload.
    config = {k: doc[k] for k in CONDITIONS}
    config.update(
        selector_index=doc.get("selector_index"),
        release_tag=doc.get("release_tag"),
        release_commit=doc.get("release_commit"),
        parameters={k: v for k, v in params.items() if k not in ("size", "work")},
        stage={
            k: stage[k]
            for k in (
                "threads",
                "offset",
                "sequence_start",
                "warm",
                "seconds",
                "telemetry",
                "driver_processes",
                "observer_connections",
                "execution",
            )
        },
        latency_population=row["latency_population"],
        seconds=row["seconds"],
    )
    return config, row, interval


def compare(docs):
    """Report brackets only between measured tiers and expose incomplete windows."""
    groups = defaultdict(dict)
    control = None
    for doc in docs:
        if doc["command"] == "populate":
            continue
        if doc["command"] != "closed":
            raise ValueError(
                "Select only the growth driver's population and closed results"
            )
        config, row, interval = _measurement(doc)
        if control is None:
            control = config
        for key, value in control.items():
            if value != config[key]:
                raise ValueError(f"Separate growth studies with different {key}")
        series = groups[row["work"]]
        if row["tier"] in series:
            raise ValueError(f"Duplicate checkpoint for {row['work']} at {row['tier']}")
        series[row["tier"]] = (row, interval, doc)
    if not groups:
        raise ValueError("Supply at least one completed baseline measurement")
    result = {}
    for work in WORK:
        if work not in groups:
            continue
        series = groups[work]
        if tuple(sorted(series)) != SIZES[: len(series)]:
            raise ValueError(
                f"Supply consecutive checkpoints starting at 10,000 for {work}"
            )
        baseline = series[SIZES[0]][0]
        windows, points = [], []
        rate_drop = None
        first_incomplete = None
        for size in sorted(series):
            row, interval, doc = series[size]
            if (
                work.startswith("W-3/")
                and row["dag_scoring"] != baseline["dag_scoring"]
            ):
                raise ValueError("Separate graph studies with different DAG scoring")
            stage = doc["result"]["stages"][0]
            failed = bool(
                doc["result"]["exit_code"] or stage["errors_including_warmup"]
            )
            if first_incomplete is None and (
                failed
                or row["unexpected"]
                or row["partial"]
                or row["conflicts"]
                or not row["useful"]
            ):
                first_incomplete = size
            if (
                windows
                and rate_drop is None
                and baseline["useful_s"]
                and all(
                    half["goodput"] <= 0.8 * baseline["useful_s"]
                    for half in interval["halves"]
                )
            ):
                rate_drop = [windows[-1]["rate"], size]
            windows.append(dict(interval, rate=size))
            stats = stage.get("postgresql", {})
            elapsed = stage.get("elapsed_s")
            cpu = stage.get("client_cpu_s")
            points.append(
                {
                    "work": work,
                    "objects": size,
                    "run": row["run"],
                    "stage": row["stage"],
                    "ops_s": row["useful_s"],
                    "change_pct": 100 * (row["useful_s"] / baseline["useful_s"] - 1)
                    if baseline["useful_s"]
                    else None,
                    "p50_ms": row.get("total_p50"),
                    "p95_ms": row.get("total_p95"),
                    "p99_ms": row.get("total_p99"),
                    "useful": row["useful"],
                    "partial": row["partial"],
                    "partial_p95_ms": row.get("partial_ms_p95"),
                    "partial_reasons": row["partial_reasons"],
                    "dag_scoring": row["dag_scoring"],
                    "unexpected": row["unexpected"],
                    "conflicts": row["conflicts"],
                    "failed": failed,
                    "client_cpu_cores": cpu / elapsed
                    if elapsed and cpu is not None
                    else None,
                    "sql_p50_ms": row.get("sql_p50"),
                    "checkout_p50_ms": row.get("checkout_p50"),
                    "close_p50_ms": row.get("close_p50"),
                    "database_bytes": stats.get("db_bytes"),
                    "statements_p50": row.get("stmts_p50"),
                    "rows_p50": row.get("rows_p50"),
                    "lineage_query_rows_p50": row.get("edge_rows_p50"),
                    "nodes_p50": row.get("nodes_p50"),
                    "edges_p50": row.get("edges_p50"),
                    "serialization_p50_ms": row.get("serialization_ms_p50"),
                    "serialization_p95_ms": row.get("serialization_ms_p95"),
                    "response_p50_bytes": row.get("bytes_p50"),
                    "blocks_read": stats.get("blocks_read"),
                    "temp_bytes": stats.get("temp_bytes"),
                    "instance_scan_rows": stats.get("generic_instance_seq_tup_read"),
                    "link_scan_rows": stats.get(
                        "generic_instance_lineage_seq_tup_read"
                    ),
                }
            )
        # Reuse the kit's two-half and repeat-at-next-step rules. A strictly
        # increasing series never includes a recovery/downshift observation.
        signals = analysis.findings(windows, baseline["warm_s"], baseline["seconds"])
        result[work] = {
            "points": points,
            "rate_drop": rate_drop,
            "first_incomplete": first_incomplete,
            "latency": signals["latency"],
            "capacity": signals["capacity"],
        }
    return {"conditions": control, "workloads": result}


def _plot(points, key, label, color):
    """Use equal spacing for decades, without joining missing latency points."""
    values = [p[key] for p in points if p[key] is not None]
    if len(values) < 2:
        return ""
    ceiling = max(values) * 1.1 or 1
    title = escape(f"{WORK[points[0]['work']]} · {label}")
    svg = [
        f'<svg viewBox="0 0 480 285" role="img" aria-label="{title}" style="width:100%;font:13px system-ui;fill:#203f49">',
        f'<title>{title}</title><text x="240" y="22" text-anchor="middle" font-weight="650">{title}</text>',
        '<text x="270" y="277" text-anchor="middle">Populated objects (count, log scale)</text>',
        f'<text transform="translate(15 132) rotate(-90)" text-anchor="middle">{label}</text>',
    ]
    for i in range(5):
        y = 220 - 44 * i
        svg.append(
            f'<path d="M88 {y}H452" stroke="#d4dfdf"/><text x="79" y="{y + 4}" text-anchor="end">{ceiling * i / 4:,.3g}</text>'
        )
    last = None
    for i, p in enumerate(points):
        x = 88 + 352 * i / (len(points) - 1)
        tick = ("10k", "100k", "1M", "10M", "100M")[i]
        svg.append(f'<text x="{x}" y="241" text-anchor="middle">{tick}</text>')
        if p[key] is None:
            last = None
            continue
        y = 220 - 176 * p[key] / ceiling
        if last:
            svg.append(
                f'<path d="M{last} L{x} {y}" stroke="{color}" stroke-width="2.5"/>'
            )
        svg.append(
            f'<circle cx="{x}" cy="{y}" r="4.5" fill="{color}"><title>{p["objects"]:,} objects · {p[key]:,.2f}</title></circle>'
        )
        last = f"{x} {y}"
    return "".join(svg) + "</svg>"


def render(result):
    c = result["conditions"]
    env = c["environment"]
    build = c["release_tag"] or "untagged"
    labels = [
        c["versions"]["daylily-tapdb"],
        build,
        c["revision"][:12],
        env.get("runner_region"),
        env.get("runner_instance_type"),
        env.get("database_instance_type"),
        env.get("aurora_version"),
        c["selector_index"],
        f"{c['stage']['threads']} clients",
        f"pool {c['pool']}",
    ]
    html = [
        "<h2>Scaling by object count</h2><p>"
        + " · ".join(report.fmt(v) for v in labels if v)
        + "</p>",
        "<p>Each workload uses its own 10,000-object baseline. A throughput warning requires a drop "
        "of at least 20% in both halves. A latency signal requires twice the baseline p95 in both halves "
        "at two successive sizes. Capacity follows the kit’s backlog and error rule. "
        "Intervals bound the first observed change. The highest tested point cannot establish a hard limit.</p>",
        "<p><a href='growth.csv'>Scaling table</a> · <a href='growth.json'>Conditions and findings</a></p>",
    ]
    if c["selector_index"] is None:
        html.append(
            "<p><strong>Selector method unrecorded.</strong> Earlier kits changed from an in-memory "
            "list at 10,000 objects to a mapped index at 100,000. Treat that step as an end-to-end "
            "comparison. The rate change alone cannot identify a database limit.</p>"
        )
    for work, name in WORK.items():
        if work not in result["workloads"]:
            html.append(f"<h3>{name}</h3><p>Awaiting the first measurement.</p>")
            continue
        group = result["workloads"][work]
        points = group["points"]
        html.append(f"<h3>{name} · {work}</h3>")
        if work.startswith("W-3/"):
            html.append(f"<p>DAG scoring · {report.fmt(points[0]['dag_scoring'])}</p>")
        notes = []
        for key, label in (
            ("rate_drop", "Throughput warning"),
            ("latency", "Repeated latency increase"),
            ("capacity", "Backlog or errors"),
        ):
            if group[key]:
                lo, hi = group[key]
                notes.append(f"{label} between {lo:,} and {hi:,} objects.")
        if group["first_incomplete"] is not None:
            notes.append(
                f"First failed or incomplete window at {group['first_incomplete']:,} objects. Review its run before drawing conclusions."
            )
        if not notes:
            notes.append(
                "Baseline only. No scaling conclusion yet."
                if len(points) == 1
                else f"No sustained signal through {points[-1]['objects']:,} objects."
            )
        html.append("<p>" + " ".join(notes) + "</p>")
        html.append(
            '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(400px,100%),1fr));gap:12px">'
        )
        html.append(_plot(points, "ops_s", "Throughput (operations/s)", "#087469"))
        html.append(_plot(points, "p95_ms", "p95 latency (ms)", "#ad521b"))
        html.append("</div>")
        html.append(
            report.table(
                [
                    "Objects (count)",
                    "Complete (ops/s)",
                    "Change (%)",
                    "p50 (ms)",
                    "p95 (ms)",
                    "p99 (ms)",
                    "Partial (count)",
                    "Partial p95 (ms)",
                    "Partial reasons (responses)",
                    "Errors (count)",
                    "Blocks read (count)",
                    "Configuration",
                ],
                [
                    [
                        report.fmt(p[k])
                        for k in (
                            "objects",
                            "ops_s",
                            "change_pct",
                            "p50_ms",
                            "p95_ms",
                            "p99_ms",
                            "partial",
                            "partial_p95_ms",
                            "partial_reasons",
                            "unexpected",
                            "blocks_read",
                        )
                    ]
                    + [
                        f'<a href="leaderboard.html#{escape(p["run"])}-{p["stage"]}-1">{escape(p["run"][:12])}</a>'
                    ]
                    for p in points
                ],
            )
        )
    html.append(
        "<details><summary>Diagnose a change in throughput or latency</summary>"
        "<p>Per-request medians exclude warm-up. Client CPU in cores is process CPU seconds "
        "divided by elapsed seconds for the whole stage. Database counters are observer deltas "
        "over the stage, including warm-up. SQL timings include driver and network time. "
        "Percentiles cannot be added or subtracted to recover time spent in other steps.</p>"
    )
    html.append(
        report.table(
            [
                "Workload",
                "Objects (count)",
                "Client CPU (cores)",
                "SQL (ms)",
                "Checkout (ms)",
                "Close (ms)",
                "Statements (count)",
                "Rows returned (count)",
                "Nodes (count)",
                "Edges (count)",
                "Payload (bytes)",
                "Object rows scanned (count)",
                "Link rows scanned (count)",
                "Temp writes (bytes)",
            ],
            [
                [
                    report.fmt(p[k])
                    for k in (
                        "work",
                        "objects",
                        "client_cpu_cores",
                        "sql_p50_ms",
                        "checkout_p50_ms",
                        "close_p50_ms",
                        "statements_p50",
                        "rows_p50",
                        "nodes_p50",
                        "edges_p50",
                        "response_p50_bytes",
                        "instance_scan_rows",
                        "link_scan_rows",
                        "temp_bytes",
                    )
                ]
                for group in result["workloads"].values()
                for p in group["points"]
            ],
        )
    )
    html.append("</details>")
    return "".join(html)


def growth_cli(argv):
    parser = argparse.ArgumentParser(prog="python -m tapdb_benchmark growth")
    parser.add_argument("--inputs", nargs="+", type=Path, required=True)
    parser.add_argument("--dest", type=Path, required=True)
    parser.add_argument("--title", required=True)
    args = parser.parse_args(argv)
    docs = []
    for path in args.inputs:
        value = json.loads(path.read_text(encoding="utf-8"))
        docs.extend(value if isinstance(value, list) else [value])
    result = compare(docs)
    report.export(docs, args.dest, args.title, summary=render(result))
    report.csv_file(
        args.dest / "growth.csv",
        [p for g in result["workloads"].values() for p in g["points"]],
    )
    (args.dest / "growth.json").write_text(
        json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    print("Growth comparison", args.dest.resolve() / "index.html")
    return 0
