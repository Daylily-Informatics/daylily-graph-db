"""Render only driver aggregates. This module has no database dependency."""

import argparse
import csv
import json
from html import escape
from pathlib import Path

from . import leaderboard, provenance

METRICS = (
    "total",
    "service",
    "queue",
    "delay",
    "checkout",
    "context",
    "sql",
    "close",
    "lock_sql",
    "stmts",
    "context_stmts",
    "rows",
    "edge_rows",
    "flushes",
    "nodes",
    "edges",
    "bytes",
    "serialization_ms",
    "items",
    "targets",
    "nonuseful_ms",
    "partial_ms",
    "new_orm_rows",
    "dirty_orm_rows",
    "adjacency",
)


def head(doc):
    return {
        k: doc[k] for k in ("run", "label", "revision", "command", "pool", "backend")
    }


def point(doc, stage, row, phase):
    result = dict(
        head(doc),
        work=stage["op"],
        mode=stage["mode"],
        tier=stage["tier"],
        clients=stage["threads"],
        offset=stage["offset"],
        sequence_start=stage.get("sequence_start"),
        warm_s=stage["warm"],
        phase=phase,
        seconds=row["seconds"],
        rate=row.get("rate"),
        offered=row["offers"],
        starts=row["started"],
        terminal=row["terminal"],
        useful=row["useful"],
        useful_s=row["goodput"],
        unfinished=row.get("unfinished"),
        partial=row.get("partial"),
        partial_reasons=json.dumps(row["partial_reasons"], sort_keys=True)
        if row.get("partial_reasons")
        else None,
        dag_scoring=doc.get("dag_scoring", "historical (unversioned)"),
        unexpected=row.get("unexpected"),
        conflicts=row.get("outcomes", {}).get("conflict", 0),
        connects=row.get("connects"),
        q=stage.get("q"),
        latency_population=stage.get("latency_population", "Complete successes"),
        backlog_delta=row.get("backlog_delta"),
        created=row.get("created"),
        existing=row.get("existing"),
        stage=stage["number"],
    )
    for key in METRICS:
        for quantile, v in zip(("p50", "p95", "p99"), row.get(key, [])):
            result[f"{key}_{quantile}"] = v
    return result


def csv_file(path, records):
    if not records:
        return
    fields = dict.fromkeys(k for row in records for k in row)
    with path.open("x", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(fields))
        writer.writeheader()
        writer.writerows(records)


def fmt(n):
    if n is None:
        return "—"
    if isinstance(n, bool):
        return "yes" if n else "no"
    if isinstance(n, int):
        return f"{n:,}"
    if isinstance(n, float):
        return f"{n:,.4f}".rstrip("0").rstrip(".")
    return escape(str(n))


def table(labels, body, cls=""):
    return (
        '<div class="scroll"><table class="'
        + cls
        + '"><thead><tr>'
        + "".join(f"<th>{escape(t)}</th>" for t in labels)
        + "</tr></thead><tbody>"
        + "".join(
            "<tr>" + "".join(f"<td>{v}</td>" for v in row) + "</tr>" for row in body
        )
        + "</tbody></table></div>"
    )


def bar(n):
    return (
        f'<span class="trace" data-value="{fmt(n)}">{fmt(n)}<i></i></span>'
        if n is not None
        else "—"
    )


def document(title, docs, rows, minutes, other, annotations, *, summary=""):
    import importlib.resources

    base = (
        importlib.resources.files("tapdb_benchmark")
        .joinpath("report.html")
        .read_text(encoding="utf-8")
    )
    sections = [summary] if summary else []
    links = [
        "<a href='leaderboard.html'>Plots and leaderboard</a>",
        "<a href='configurations.json'>Run configurations</a>",
        "<a href='aggregates.json'>All aggregates</a>",
        "<a href='environment.csv'>Compute and database</a>",
    ]
    execution = [
        [
            fmt(doc["label"]),
            fmt(stage["number"]),
            fmt(stage["driver_processes"]),
            fmt(stage["execution"]["processes"]),
            fmt(stage["execution"]["active_processes"]),
            fmt(stage["execution"]["pool_sizes"]),
            fmt(stage["observer_connections"]),
            fmt(stage["parent_cpu_s"]),
            fmt(stage["child_cpu_s"]),
            fmt(stage["client_cpu_s"]),
            fmt(doc["run"]),
        ]
        for doc in docs
        for stage in doc["result"].get("stages", [])
        if "execution" in stage
    ]
    if execution:
        sections.append("<h2>Execution layout and CPU per stage</h2>")
        sections.append(
            table(
                [
                    "Experiment",
                    "Stage",
                    "Drivers",
                    "Execution processes",
                    "Active processes",
                    "Pool slots per process",
                    "Observers",
                    "Parent CPU (s)",
                    "Child CPU (s)",
                    "Combined CPU (s)",
                    "Run",
                ],
                execution,
            )
        )
    sections.append("<h2>Compute and database environment</h2>")
    sections.append(
        table(
            ["Experiment", "Runner", "Database", "PostgreSQL", "Aurora", "Run"],
            [
                [
                    fmt(d["label"]),
                    " · ".join(
                        fmt(v)
                        for k, v in d["environment"].items()
                        if k
                        in {
                            "runner_provider",
                            "runner_region",
                            "runner_zone",
                            "runner_instance_type",
                            "runner_architecture",
                        }
                    ),
                    " · ".join(
                        fmt(v)
                        for k, v in d["environment"].items()
                        if k
                        in {
                            "database_provider",
                            "database_service",
                            "database_region",
                            "database_zone",
                            "database_instance_type",
                            "database_storage",
                        }
                    ),
                    fmt(d["environment"]["postgresql_version"]),
                    fmt(d["environment"].get("aurora_version")),
                    fmt(d["run"]),
                ]
                for d in docs
            ],
        )
    )
    if rows:
        if any(
            i.get("halves")
            for doc in docs
            for s in doc["result"].get("stages", [])
            for i in s["intervals"]
        ):
            links.append("<a href='halves.csv'>Half windows</a>")
        if any(
            i.get("components")
            for doc in docs
            for s in doc["result"].get("stages", [])
            for i in s["intervals"]
        ):
            links.append("<a href='components.csv'>Traffic mix</a>")
        links.append("<a href='stages.csv'>Stages</a>")
        if minutes:
            links.append("<a href='minutes.csv'>Minute windows</a>")
        sections.append("""<h2>Request measurements</h2>
        <p>Compare the same operation, shape, duration and revision. Bars scale within each visible column.
        Scheduled latency starts when a request was due. Useful work counts complete successes in the completion window.</p>
        <div class="filter"><label>Experiment <select id="label"></select></label>
        <label>Workload <select id="work"></select></label>
        <label>Mode <select id="mode"></select></label><label id="timeunit">Charts <select id="detail"><option value="phases">Measured intervals</option><option value="minutes">Minute windows</option></select></label><output id="visible" aria-live="polite"></output></div><div class="figures" id="figures"><div><b>Useful throughput</b><div id="throughput"></div></div><div><b>End-to-end latency</b><div id="latency"></div></div><div><b>Unfinished work at window end</b><div id="backlog"></div></div></div>
        <p class="note" id="chart-note" aria-live="polite"></p>""")
        body = []
        for row in rows:
            body.append(
                [
                    fmt(row["label"]),
                    fmt(row["work"]),
                    fmt(row["mode"]),
                    fmt(row["tier"]),
                    fmt(row["clients"]),
                    fmt(row["pool"]),
                    fmt(row["seconds"]),
                    fmt(row["rate"]),
                    bar(row["useful_s"]),
                    bar(row.get("total_p95")),
                    fmt(row.get("total_p99")),
                    fmt(row.get("checkout_p95")),
                    fmt(row.get("service_p95")),
                    fmt(row.get("sql_p95")),
                    fmt(row["unfinished"]),
                    fmt(row["partial"]),
                    fmt(row["unexpected"]),
                    fmt(row["conflicts"]),
                    fmt(row["revision"][:10]),
                    fmt(row["phase"]),
                    fmt(row["run"]),
                    fmt(row["stage"]),
                    fmt(row["dag_scoring"]),
                    fmt(row.get("partial_ms_p95")),
                    fmt(row["partial_reasons"]),
                ]
            )
        sections.append(
            table(
                [
                    "Experiment",
                    "Operation",
                    "Mode",
                    "Objects",
                    "Clients",
                    "Pool",
                    "Seconds",
                    "Offered/s",
                    "Useful/s",
                    "p95 ms",
                    "p99 ms",
                    "Checkout p95",
                    "Worker p95",
                    "SQL p95",
                    "Pending",
                    "Partial",
                    "Errors",
                    "Conflicts",
                    "Revision",
                    "Phase",
                    "Run",
                    "Stage",
                    "DAG scoring",
                    "Partial p95 ms",
                    "Partial reasons (responses)",
                ],
                body,
                "stages",
            )
        )
        sections.append("""<p class="note">A dash means unmeasured or inapplicable. Timings are milliseconds.
        DAG scoring dag-v2/2 excludes partial or truncated graphs from useful throughput and complete latency.
        One partial response can have several reasons. Historical scores retain the original rules.
        Older drivers could count a partial-only graph as useful. Historical point-driver latency includes successful partial graphs.
        See the latency population in the stage CSV.
        A cohort can still have unfinished work at the end even when the final drain completes.</p>""")
    if annotations:
        sections.append(
            "<h2>Scheduled observations</h2><p>Each experiment keeps its own reference. A blank interval means no qualifying observation in the measured phases.</p>"
        )
        sections.append(
            table(
                [
                    "Experiment",
                    "Operation",
                    "Reference Q",
                    "Latency onset /s",
                    "Capacity onset /s",
                    "Recovery seconds",
                    "Drain seconds",
                ],
                [
                    [
                        fmt(e[k])
                        for k in (
                            "label",
                            "work",
                            "q",
                            "latency",
                            "capacity",
                            "recovery_s",
                            "drain_s",
                        )
                    ]
                    for e in annotations
                ],
            )
        )
    if any(d["result"].get("growth_intervals") for d in docs):
        links.append("<a href='population.csv'>Population intervals</a>")
    if other:
        links.append("<a href='operations.csv'>Operating measurements</a>")
        sections.append(
            "<h2>Diagnostics, delivery and recovery</h2><p>Operation outcomes, including native refusals, stay attached to their original revision.</p>"
        )
        body = []
        for meta, entry in other:
            values = [
                f"<b>{escape(k.replace('_', ' '))}</b> {fmt(v)}"
                for k, v in entry.items()
                if k not in ("operation", "phase", "workload") and v is not None
            ]
            name = entry.get("operation", entry.get("phase", meta["command"]))
            body.append(
                [
                    fmt(meta["label"]),
                    fmt(name),
                    fmt(meta["revision"][:10]),
                    " · ".join(values),
                ]
            )
        sections.append(
            table(["Experiment", "Operation", "Revision", "Result"], body, "details")
        )
    if minutes:
        sections.append("<details><summary>Minute windows including warm-up</summary>")
        sections.append(
            table(
                [
                    "Experiment",
                    "Operation",
                    "Phase",
                    "Minute",
                    "Offers",
                    "Starts",
                    "Useful/s",
                    "Pending",
                    "p95 ms",
                    "p99 ms",
                    "Run",
                    "Stage",
                ],
                [
                    [
                        fmt(row.get(k))
                        for k in (
                            "label",
                            "work",
                            "phase",
                            "minute",
                            "offered",
                            "starts",
                            "useful_s",
                            "unfinished",
                            "total_p95",
                            "total_p99",
                            "run",
                            "stage",
                        )
                    ]
                    for row in minutes
                ],
                "minutes",
            )
        )
        sections.append("</details>")
    sections.append("<details><summary>Run configuration and attribution</summary>")
    sections.append(
        table(
            [
                "Experiment",
                "Run",
                "Revision",
                "Schema",
                "Backend",
                "PostgreSQL",
                "Client",
                "Packages",
                "Driver",
                "Exit",
            ],
            [
                [
                    fmt(doc["label"]),
                    fmt(doc["run"]),
                    fmt(doc["revision"]),
                    fmt(doc.get("schema_revision")),
                    fmt(doc["backend"]),
                    fmt(
                        doc.get("database_version")
                        or next(
                            (
                                ".".join(map(str, s["postgres_version"]))
                                for s in doc["result"].get("stages", [])
                                if s.get("postgres_version")
                            ),
                            None,
                        )
                    ),
                    " · ".join(
                        fmt(doc.get(k))
                        for k in ("platform", "architecture", "logical_cpus", "python")
                    ),
                    " · ".join(
                        f"{escape(k)} {fmt(v)}"
                        for k, v in doc.get("versions", {}).items()
                    ),
                    fmt(doc["tool_version"]),
                    fmt(doc["result"]["exit_code"]),
                ]
                for doc in docs
            ],
        )
    )
    sections.append("</details>")
    return (
        base.replace("{{TITLE}}", escape(title))
        .replace("{{LINKS}}", "".join(links))
        .replace("{{RUNS}}", fmt(len(docs)))
        .replace("{{STAGES}}", fmt(len(rows)))
        .replace("{{REVS}}", fmt(len(set(d["revision"] for d in docs))))
        .replace("{{BODY}}", "\n".join(sections))
    )


def _population_row(doc, interval):
    """Keep write windows separate from the scored measurement tables."""
    row = {
        **head(doc),
        "kit_revision": doc.get("kit_revision"),
        "schema_revision": doc.get("schema_revision"),
    }
    for key, value in interval.items():
        if key == "per_batch":
            for name, summary in value.items():
                for statistic, observation in summary.items():
                    row[f"per_batch_{name}_{statistic}"] = observation
        elif isinstance(value, dict):
            for name, metric in value.items():
                row[f"{key}_{name}"] = (
                    json.dumps(metric, sort_keys=True)
                    if isinstance(metric, dict)
                    else metric
                )
        else:
            row[key] = value
    return row


def export(docs, dest, title, *, summary=""):
    if not docs:
        raise ValueError("No aggregate results supplied")
    rows, minutes, other, observations = [], [], [], []
    half_rows, components = [], []
    for d in docs:
        if d.get("format") != "tapdb-benchmark/2":
            raise ValueError(
                "Use benchmark format 2 with recorded deployment conditions"
            )
        result = d["result"]
        for stage in result.get("stages", []):
            for p, row in enumerate(stage["intervals"], 1):
                rows.append(point(d, stage, row, p))
                for half, part in enumerate(row.get("halves", []), 1):
                    entry = point(d, stage, part, p)
                    entry.update(half=half, rate=row.get("rate"))
                    half_rows.append(entry)
                for operation, part in row.get("components", {}).items():
                    entry = point(d, stage, part, p)
                    entry.update(component=operation, rate=row.get("rate"))
                    components.append(entry)
                for minute, part in enumerate(row.get("minutes", []), 1):
                    item = point(d, stage, part, p)
                    item.update(minute=minute, rate=row.get("rate"))
                    minutes.append(item)
            if "findings" in stage:
                f = stage["findings"]

                def bracket(key):
                    return " – ".join(fmt(v) for v in f[key]) if f.get(key) else None

                observations.append(
                    dict(
                        label=d["label"],
                        work=stage["op"],
                        q=stage.get("q"),
                        latency_population=stage.get(
                            "latency_population", "Complete successes"
                        ),
                        backlog_delta=row.get("backlog_delta"),
                        created=row.get("created"),
                        existing=row.get("existing"),
                        latency=bracket("latency"),
                        capacity=bracket("capacity"),
                        recovery_s=f.get("recovery_s"),
                        drain_s=stage["drain_s"],
                    )
                )
        if "stages" not in result:
            for cell in result.get("cells") or [result]:
                other.append(
                    (
                        head(d),
                        {
                            k: json.dumps(v, sort_keys=True)
                            if k == "partial_reasons"
                            else v
                            for k, v in cell.items()
                            if isinstance(v, (int, float, str, bool))
                            or (k == "partial_reasons" and v)
                        },
                    )
                )
    configs, entries = leaderboard.prepare(docs, rows)
    dest.mkdir(parents=True, exist_ok=False)
    leaderboard.render(dest, title, configs, entries, docs)
    csv_file(
        dest / "leaderboard.csv",
        sorted(
            (r for r in entries if r.get("is_peak")),
            key=lambda r: (r["protocol"], r["rank"], r["run"]),
        ),
    )
    csv_file(dest / "measurements.csv", entries)
    csv_file(
        dest / "environment.csv",
        [
            {
                **head(d),
                "contributor": d.get("contributor"),
                "started_utc": d["started_utc"],
                "driver_version": d["tool_version"],
                "release_tag": d.get("release_tag"),
                "release_commit": d.get("release_commit"),
                "kit_revision": d.get("kit_revision"),
                "schema_revision": d["schema_revision"],
                "python": d["python"],
                **d["environment"],
                **{f"package_{k}": v for k, v in d["versions"].items()},
            }
            for d in docs
        ],
    )
    csv_file(
        dest / "population.csv",
        [
            _population_row(d, interval)
            for d in docs
            for interval in d["result"].get("growth_intervals", [])
        ],
    )
    csv_file(dest / "stages.csv", rows)
    csv_file(dest / "minutes.csv", minutes)
    csv_file(dest / "halves.csv", half_rows)
    csv_file(dest / "components.csv", components)
    csv_file(dest / "operations.csv", [{**m, **r} for m, r in other])
    (dest / "aggregates.json").write_text(
        json.dumps(docs, allow_nan=False, indent=2) + "\n", encoding="utf-8"
    )
    (dest / "index.html").write_text(
        document(title, docs, rows, minutes, other, observations, summary=summary),
        encoding="utf-8",
    )


def report_cli(argv):
    parser = argparse.ArgumentParser(
        prog="python -m tapdb_benchmark report",
        description="Render aggregate-only JSON files into an offline report in a new directory.",
    )
    parser.add_argument("--inputs", nargs="+", type=Path, required=True)
    parser.add_argument("--dest", type=Path, required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument(
        "--contributor",
        help="Public alias for these inputs. Omit when combining attributed submissions.",
    )
    provenance.options(parser)
    opts = parser.parse_args(argv)
    docs = []
    for path in opts.inputs:
        data = json.loads(path.read_text(encoding="utf-8"))
        docs.extend(data if isinstance(data, list) else [data])
    for doc in docs:
        provenance.attribute(doc, opts)
    if opts.contributor:
        from .__main__ import public_name

        name = public_name(opts.contributor)
        for doc in docs:
            if doc.setdefault("contributor", name) != name:
                parser.error("Cannot reassign a submission to another contributor")
    export(docs, opts.dest, opts.title)
    print("Report", opts.dest.resolve() / "index.html")
    return 0
