"""Build a private, static leaderboard from the same intervals as the detailed report."""

import json
import re
from collections import defaultdict
from html import escape
from importlib.resources import files
from pathlib import Path


def key_for(doc, row):
    """Match the whole calibration procedure, including preceding client counts."""
    return json.dumps(
        {
            "driver": doc["tool_version"],
            "selector_index": doc.get("selector_index"),
            "format": doc["format"],
            "shape": "tiered",
            "client_revision": doc["revision"],
            "release_tag": doc.get("release_tag"),
            "release_commit": doc.get("release_commit"),
            "schema_revision": doc["schema_revision"],
            "tapdb": doc["versions"]["daylily-tapdb"],
            "meridian": doc["versions"]["meridian-euid"],
            "issuance_version": doc["issuance_version"],
            "pool_overflow": doc["pool_overflow"],
            "parameters": doc["parameters"],
            "work": row["work"],
            "tier": row["tier"],
            "offset": row["offset"],
            "warm_s": row["warm_s"],
            "seconds": row["seconds"],
            "latency_population": row["latency_population"],
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def disposition(doc, stage, row):
    if row["mode"] != "closed" or doc["command"] != "closed":
        return "Diagnostic" if row["mode"] == "probe" else "Outside calibration"
    if row["work"] != "W-1/typed" or doc["parameters"]["work"] != ["W-1/typed"]:
        return "Other workload"
    if (row["warm_s"], row["seconds"]) != (60, 300):
        return "Other duration"
    if doc["result"]["exit_code"] or stage["errors_including_warmup"]:
        return "Run errors"
    if (
        row["partial"]
        or row["unexpected"]
        or row["conflicts"]
        or stage["conflicts_including_warmup"]
        or not row["useful"]
        or row.get("total_p95") is None
    ):
        return "Incomplete or conflicting results"
    return "Eligible"


def prepare(docs, rows):
    """Preserve generated run IDs. Labels are public display text, never join keys."""
    configs = {}
    stages = {}
    sources = {}
    for doc in docs:
        run = doc["run"]
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", run):
            raise ValueError("Expected a public benchmark run ID")
        if run in sources:
            raise ValueError(f"Duplicate run {run}. Include each aggregate only once.")
        sources[run] = doc
        config = {k: v for k, v in doc.items() if k != "result"}
        config["exit_code"] = doc["result"]["exit_code"]
        if doc["command"] in {"probe", "closed", "open", "curve"}:
            # These commands use dataset.load, which requires the tiered shape.
            config["dataset_shape"] = "tiered"
        config["stages"] = []
        configs[run] = config
        for stage in doc["result"].get("stages", []):
            stages[run, stage["number"]] = stage
            info = {
                k: stage[k]
                for k in (
                    "number",
                    "op",
                    "mode",
                    "tier",
                    "threads",
                    "warm",
                    "seconds",
                    "telemetry",
                    "offset",
                    "sequence_start",
                    "started_utc",
                    "q",
                    "elapsed_s",
                    "drain_s",
                    "findings",
                    "latency_population",
                    "errors_including_warmup",
                    "conflicts_including_warmup",
                    "driver_processes",
                    "driver_clients",
                    "observer_connections",
                    "execution",
                    "client_cpu_s",
                    "parent_cpu_s",
                    "child_cpu_s",
                )
                if k in stage
            }
            info["phases"] = [
                {"phase": n, "rate": i.get("rate"), "seconds": i["seconds"]}
                for n, i in enumerate(stage["intervals"], 1)
            ]
            config["stages"].append(info)

    by_run = defaultdict(list)
    results = []
    for row in rows:
        run = row["run"]
        doc = sources[run]
        stage = stages[run, row["stage"]]
        state = disposition(doc, stage, row)
        entry = {
            **doc["environment"],
            "contributor": doc.get("contributor"),
            "status": state,
            "rank": None,
            "entries": None,
            "protocol": None,
            **row,
            "stage_utc": stage["started_utc"],
            "telemetry": stage["telemetry"],
            "schema_revision": doc["schema_revision"],
            "driver_version": doc["tool_version"],
            "driver_processes": stage.get("driver_processes"),
            "execution_processes": stage.get("execution", {}).get("processes"),
            "active_processes": stage.get("execution", {}).get("active_processes"),
            "pool_sizes": stage.get("execution", {}).get("pool_sizes"),
            "observer_connections": stage.get("observer_connections"),
            "stage_parent_cpu_s": stage.get("parent_cpu_s"),
            "stage_child_cpu_s": stage.get("child_cpu_s"),
            "stage_client_cpu_s": stage.get("client_cpu_s"),
            "kit_revision": doc.get("kit_revision"),
            "release_tag": doc.get("release_tag"),
            "release_commit": doc.get("release_commit"),
            "tapdb_version": doc["versions"].get("daylily-tapdb"),
            "dataset_shape": configs[run].get("dataset_shape"),
        }
        by_run[run].append(entry)
        results.append(entry)

    # One entry per submission, not one vote per point in a client sweep.
    groups = defaultdict(list)
    for run, series in by_run.items():
        doc = sources[run]
        if not any(e["status"] == "Eligible" for e in series):
            continue
        schedule = doc["parameters"]["clients"]
        if (
            any(e["status"] != "Eligible" for e in series)
            or [e["clients"] for e in series] != schedule
            or len({key_for(doc, e) for e in series}) != 1
        ):
            for entry in series:
                entry["status"] = "Incomplete sweep"
            continue
        best = max(series, key=lambda e: e["useful_s"])
        best["is_peak"] = True
        groups[key_for(doc, best)].append(best)

    for protocol, group in groups.items():
        # Equal unrounded aggregate scores share a place.
        higher = None
        for position, best in enumerate(sorted(group, key=lambda e: -e["useful_s"]), 1):
            if best["useful_s"] != higher:
                rank = position
                higher = best["useful_s"]
            for entry in by_run[best["run"]]:
                entry.update(
                    protocol=protocol,
                    rank=rank,
                    entries=len(group),
                    peak_stage=best["stage"],
                    peak_useful_s=best["useful_s"],
                    rank_badge=f"badges/{best['run']}.svg",
                )
    return configs, results


def badge(label, value, color, description):
    """Local SVG with accessible context, no network references or tracking."""
    left = len(label) * 7 + 18
    right = len(value) * 7 + 18
    return f"""<svg xmlns="http://www.w3.org/2000/svg" role="img" width="{left + right}"
 height="24" viewBox="0 0 {left + right} 24" aria-labelledby="title desc">
<title id="title">{escape(label)} · {escape(value)}</title><desc id="desc">{escape(description)}</desc>
<clipPath id="mask"><rect width="100%" height="24" rx="5"/></clipPath>
<g clip-path="url(#mask)"><rect width="{left}" height="24" fill="#20344b"/>
<rect x="{left}" width="{right}" height="24" fill="{color}"/></g>
<g font-family="DejaVu Sans Mono,monospace" text-anchor="middle" font-size="11" fill="#fff">
<text x="{left / 2}" y="16">{escape(label)}</text>
<text x="{left + right / 2}" y="16">{escape(value)}</text></g></svg>
"""


def write_badges(dest: Path, results):
    artwork = {}
    lines = [
        "# TapDB configuration rankings",
        "",
        "Each badge links to the scored measurement. Rebuild after adding entries.",
        "A single submission is a baseline. Equal scores share a place.",
        "",
    ]
    for row in results:
        if not row.get("is_peak"):
            continue
        (dest / "badges").mkdir(exist_ok=True)
        anchor = f"{row['run']}-{int(row['stage'])}-{int(row['phase'])}"
        link = f"leaderboard.html#{anchor}"
        entry = row["contributor"] or row["label"]
        details = (
            f"{entry} · {row['label']} · TapDB {row['tapdb_version']} · "
            f"W-1 typed · {row['tier']:,} objects · {row['clients']} clients at peak · "
            f"pool {row['pool']} · 300 s · {row['database_service']} "
            f"{row.get('aurora_version', row['postgresql_version'])} · "
            f"{row['useful_s']:,.2f} reads/s · p95 {row['total_p95']:,.2f} ms · "
            f"{row['run']} · stage {row['stage']}"
        )
        filename = row["rank_badge"]
        label = f"TapDB {row['tapdb_version']} · {row['tier']:,} objects · pool {row['pool']}"
        value = f"Rank {row['rank']} of {row['entries']}"
        if row["entries"] == 1:
            value += " · baseline"
        color = "#00695d" if row["entries"] > 1 else "#526475"
        artwork[filename] = badge(label, value, color, details)
        (dest / filename).write_text(artwork[filename], encoding="utf-8")
        lines.extend([details, "", f"[![{label} {value}]({filename})]({link})", ""])
    if artwork:
        (dest / "BADGES.md").write_text("\n".join(lines), encoding="utf-8")
    return artwork


def render(dest, title, configs, results, docs):
    artwork = write_badges(dest, results)
    (dest / "configurations.json").write_text(
        json.dumps(configs, allow_nan=False, indent=2) + "\n", encoding="utf-8"
    )
    # The page can be opened alone. Do not embed the raw private event stream.
    payload = {
        "configs": configs,
        "points": results,
        "badges": artwork,
        "operations": {
            d["run"]: d["result"] for d in docs if "stages" not in d["result"]
        },
    }
    data = json.dumps(payload, allow_nan=False, separators=(",", ":")).replace(
        "<", "\\u003c"
    )
    template = (
        files("tapdb_benchmark")
        .joinpath("leaderboard.html")
        .read_text(encoding="utf-8")
    )
    script = (
        files("tapdb_benchmark").joinpath("leaderboard.js").read_text(encoding="utf-8")
    )
    (dest / "leaderboard.html").write_text(
        template.replace("%%SCRIPT%%", script)
        .replace("%%TITLE%%", escape(title))
        .replace("%%DATA%%", data),
        encoding="utf-8",
    )
