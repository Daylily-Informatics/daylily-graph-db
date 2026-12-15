"""Offline graph presentation timings from a TapDB source checkout.

Supply a directory containing cytoscape.min.js, dagre.min.js and
cytoscape-dagre.js. Install Playwright and its three engines separately.
All measured graphs are synthetic. This does not measure API or SQL latency.
"""

import argparse
import json
import math
import os
import platform
import statistics
import subprocess
from collections import defaultdict
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path

from playwright.sync_api import BrowserContext, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "daylily_tapdb" / "gui" / "static"
VENDORS = ("cytoscape.min.js", "dagre.min.js", "cytoscape-dagre.js")
SCRIPTS = ("tapdb-graph-model.js", "tapdb-graph-renderers.js", "tapdb-graph-browser.js")
MODES = ("classic", "default", "themed", "svg")
VIEWPORT = {"width": 1440, "height": 900}
DOCUMENT = """<!doctype html>
<meta charset="utf-8">
<style>body{margin:0}#host{position:relative;width:100vw;height:100vh}</style>
<select id="layout-select" hidden><option value="dagre">Dagre</option></select>
<div id="host"></div>"""


def snapshot(branches: list[str], *, parallel: bool) -> dict:
    """In-memory labels stand in for owner-provided identities."""
    labels = ["source", *branches, "pool"]
    links = [("source", branch) for branch in branches]
    links.extend((branch, "pool") for branch in branches)
    if parallel:
        links.append((branches[0], "pool"))

    def record(label, **data):
        return {"data": {"service_id": "fixture", "id": label, "euid": label, **data}}

    return {
        "meta": {"contract": "dag:v2", "service_id": "fixture", "start": "source"},
        "warnings": [],
        "elements": {
            "nodes": [
                record(
                    label,
                    record_type="instance",
                    display_label=label,
                    type="sample",
                    subtype="aliquot",
                    color="#286990",
                )
                for label in labels
            ],
            "edges": [
                record(
                    f"lineage_{i}",
                    source=source,
                    target=target,
                    relationship_type="derived_from",
                )
                for i, (source, target) in enumerate(links)
            ],
        },
    }


MOUNT = """
async ({snapshot, mode}) => {
    const paint = () => new Promise(resolve =>
        requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
    await paint();
    const heap = () => performance.memory?.usedJSHeapSize ?? null;
    const tasks = [];
    const observer = window.PerformanceObserver?.supportedEntryTypes?.includes('longtask')
        ? new PerformanceObserver(list => tasks.push(...list.getEntries())) : null;
    observer?.observe({type: 'longtask'});
    const host = document.getElementById('host');
    const metrics = {heap_before_bytes: heap()};
    const start = performance.now();
    let api;
    if (mode === 'classic') {
        const graph = initCytoscape(host, snapshot.elements);
        const begin = performance.now();
        applyLayout(false);
        metrics.layout_draw_ms = performance.now() - begin;
        api = {
            select: id => graph.getElementById(id).select(),
            trace: (id, direction) => runWaveFromNode(graph.getElementById(id), direction),
            destroy: () => graph.destroy(),
        };
    } else {
        const factory = mode === 'svg'
            ? TapDBGraphRenderers.svg : TapDBGraphRenderers.cytoscape;
        const options = {
            cytoscape: window.cytoscape,
            renderer(container, opts) {
                const renderer = factory(container, opts);
                return {...renderer, update(frame) {
                    const begin = performance.now();
                    renderer.update(frame);
                    metrics.layout_draw_ms ??= performance.now() - begin;
                }};
            },
        };
        if (mode === 'themed') options.theme = {accent: '#8a2376'};
        api = TapDBGraphBrowser.mount(host, snapshot, options);
    }
    await paint();
    metrics.first_usable_paint_ms = performance.now() - start;
    window.measureInteractions = async () => {
        for (const [name, action] of [
            ['selection', () => api.select('pool')],
            ['trace', () => api.trace('pool', 'parents')],
        ]) {
            const begin = performance.now();
            action();
            metrics[name + '_call_ms'] = performance.now() - begin;
            await paint();
            metrics[name + '_paint_ms'] = performance.now() - begin;
        }
        metrics.heap_after_bytes = heap();
        if (observer) {
            tasks.push(...observer.takeRecords());
            observer.disconnect();
        }
        metrics.long_tasks_count = observer ? tasks.length : null;
        metrics.long_tasks_total_ms = observer
            ? tasks.reduce((total, entry) => total + entry.duration, 0) : null;
        api.destroy();
        return metrics;
    };
    return {
        cytoscape: cytoscape.version, dagre: dagre.version,
        cytoscape_dagre: window.cytoscapeDagre?.version ?? 'unreported',
    };
}
"""


def measure(context: BrowserContext, scripts, css, graph, mode):
    page = context.new_page()
    try:
        page.set_content(DOCUMENT)
        page.add_style_tag(content=css)
        for script in scripts:
            page.add_script_tag(content=script)
        requests = []
        page.on("request", lambda request: requests.append(request.resource_type))
        libraries = page.evaluate(MOUNT, {"snapshot": graph, "mode": mode})
        during_mount = len(requests)
        metrics = page.evaluate("() => window.measureInteractions()")
        metrics["requests_during_mount"] = during_mount
        metrics["requests_after_mount"] = len(requests) - during_mount
        return libraries, metrics
    finally:
        page.close()


def summarize(samples):
    result = {}
    for key in samples[0]:
        values = sorted(row[key] for row in samples if row[key] is not None)
        if values:
            result[key] = {
                "n": len(values),
                "median": round(statistics.median(values), 3),
                "p95": round(values[math.ceil(0.95 * len(values)) - 1], 3),
            }
        else:
            result[key] = {"n": 0, "status": "unavailable"}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", required=True, type=Path, help=", ".join(VENDORS))
    parser.add_argument("--samples", type=int, default=20, help="Per fixture and mode")
    parser.add_argument("--degree", type=int, default=128, help="Fan-out and fan-in")
    args = parser.parse_args()
    if args.samples < 1 or args.degree < 2:
        parser.error("Require at least one sample and two high-degree branches")

    paths = [
        *(args.assets / name for name in VENDORS),
        STATIC / "js" / "tapdb-graph.js",
        *(STATIC / "js" / name for name in SCRIPTS),
    ]
    scripts = [path.read_text(encoding="utf-8") for path in paths]
    css = (STATIC / "css" / "tapdb-graph-browser.css").read_text(encoding="utf-8")
    fixtures = {
        "diamond_parallel": snapshot(["left", "right"], parallel=True),
        "high_degree": snapshot(
            [f"branch_{i}" for i in range(args.degree)], parallel=False
        ),
    }
    report = {
        "started_utc": datetime.now(UTC).isoformat(),
        "source": subprocess.check_output(
            ["git", "describe", "--tags", "--always", "--dirty", "--long"],
            cwd=ROOT,
            text=True,
        ).strip(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "logical_cpus": os.cpu_count(),
        "python": platform.python_version(),
        "playwright": version("playwright"),
        "viewport_css_px": VIEWPORT,
        "samples_per_case": args.samples,
        "methods": {
            "scope": "Headless offline synthetic snapshots. No service, SQL or API timings.",
            "order": "Fresh page per observation, rotating mode order. No warmup exclusion.",
            "paint": "Two animation frames from call start, excluding asset injection.",
            "layout_draw_ms": "Classic applyLayout or first renderer update, including drawing.",
            "classic": "Cytoscape renderer only. No management shell or details request.",
            "trace": "Parents from pool. Call and next paint exclude full animation duration.",
            "heap": "Approximate used JS heap before mount and after trace paint if exposed.",
            "long_tasks": "PerformanceObserver longtask entries from mount through trace paint.",
            "requests": "Attempted requests during mount, then through interaction and teardown.",
            "p95": "Nearest rank. Null raw readings mean the browser lacks that measurement.",
        },
        "engines": [],
    }
    with sync_playwright() as playwright:
        for name in ("chromium", "firefox", "webkit"):
            browser = getattr(playwright, name).launch(headless=True)
            try:
                context = browser.new_context(
                    viewport=VIEWPORT, offline=True, service_workers="block"
                )
                context.route("**/*", lambda route: route.abort())
                engine = {"name": name, "version": browser.version, "cases": []}
                for fixture, graph in fixtures.items():
                    results = defaultdict(list)
                    for trial in range(args.samples):
                        offset = trial % len(MODES)
                        for mode in MODES[offset:] + MODES[:offset]:
                            libraries, sample = measure(
                                context, scripts, css, graph, mode
                            )
                            engine["libraries"] = libraries
                            results[mode].append(sample)
                    for mode, samples in results.items():
                        engine["cases"].append(
                            {
                                "fixture": fixture,
                                "nodes": len(graph["elements"]["nodes"]),
                                "edges": len(graph["elements"]["edges"]),
                                "mode": mode,
                                "summary": summarize(samples),
                                "samples": samples,
                            }
                        )
                report["engines"].append(engine)
                context.close()
            finally:
                browser.close()
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
