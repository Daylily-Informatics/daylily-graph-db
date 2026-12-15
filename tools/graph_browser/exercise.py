"""Offline browser acceptance with source or installed TapDB assets.

Run directly with --assets as for compare.py. The page and every response are
fulfilled in memory. No operator config, running database or server is used.
"""

import argparse
from pathlib import Path
from urllib.parse import urlsplit

from compare import SCRIPTS, STATIC, VENDORS, VIEWPORT, snapshot
from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader
from playwright.sync_api import expect, sync_playwright


def fixture():
    graph = snapshot(["left", "right"], parallel=True)
    nodes = graph["elements"]["nodes"]
    nodes[0]["data"].update(
        category="reference",
        type="external_identifier",
        subtype="opaque",
        version="1.0",
        properties={"namespace": "lab", "value": "00:Tube/a.1"},
        record_revision=3,
        created_dt="2026-01-01T00:00:00Z",
    )
    nodes[1]["data"]["created_dt"] = "2026-01-01T00:00:07.400Z"
    nodes[2]["data"]["created_dt"] = "2026-01-01T00:00:07.400Z"
    nodes[3]["data"]["created_dt"] = "2026-01-01T00:00:08Z"
    graph["elements"]["edges"][0]["data"]["presentation"] = {
        "asserted_at": "2026-01-01T00:00:10Z"
    }
    graph["warnings"] = [{"service_id": "fixture", "euid": "left", "message": "Gap"}]
    graph["meta"].update(partial=True, truncated=False)
    return graph


def management_page(static):
    loader = ChoiceLoader(
        [
            DictLoader({"base.html": "<!doctype html><head>{% block head %}{% endblock %}"
                        "</head><body>{% block content %}{% endblock %}"
                        "{% block scripts %}{% endblock %}</body>"}),
            FileSystemLoader(static.parent / "templates"),
        ]
    )
    return Environment(loader=loader, autoescape=True).get_template("graph.html").render(
        user={"role": "viewer"},
        euid="source",
        depth=2,
        max_nodes=150,
        max_edges=250,
        tapdb_version="fixture",
        tapdb_gui_url=lambda request, path: path,
    )


def exercise(browser, static, vendor):
    context = browser.new_context(
        viewport=VIEWPORT, has_touch=True, reduced_motion="reduce", service_workers="block"
    )
    page = context.new_page()
    page.set_default_timeout(6000)
    requests, errors, pending = [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    graph = fixture()
    scripts = {name: (vendor / name).read_text() for name in VENDORS}
    scripts["tapdb-graph.js"] = ";\n".join(
        (static / "js" / name).read_text() for name in (*SCRIPTS, "tapdb-graph.js")
    )

    def answer(route):
        url = urlsplit(route.request.url)
        file = url.path.split("/")[-1]
        if url.path == "/graph":
            route.fulfill(content_type="text/html", body=management_page(static))
        elif file in scripts:
            route.fulfill(
                content_type="application/javascript",
                headers={"Access-Control-Allow-Origin": "*"},
                body=scripts[file],
            )
        elif url.path == "/favicon.ico":
            route.fulfill(status=204)
        else:
            requests.append((route.request.method, url.path, url.query))
            if url.path == "/api/graph":
                route.fulfill(json=graph)
            elif url.path.startswith("/api/dag/v2/object/"):
                pending.append(route)
            else:
                route.abort()

    context.route("**/*", answer)
    page.goto("https://fixture.invalid/graph")
    page.add_style_tag(content=(static / "css" / "tapdb-graph-browser.css").read_text())
    button = page.locator("#graph-browse")
    expect(button).to_be_enabled()
    initial = ("GET", "/api/graph", "start_euid=source&depth=2&max_nodes=150&max_edges=250")
    assert requests == [initial], requests
    button.click()
    viewer = page.locator(".tdg-browser")
    expect(viewer).to_be_visible()
    expect(viewer.locator(".tdg-inspector")).to_contain_text("00:Tube/a.1")
    expect(viewer.locator(".tdg-inspector")).to_contain_text("source")
    viewer.get_by_role("button", name="Children", exact=True).tap()
    expect(viewer.locator(".tdg-levels li")).to_have_count(2)
    expect(viewer.locator(".tdg-levels li").last).to_contain_text("3 links")
    viewer.get_by_role("button", name="Gap").click()
    expect(viewer.locator(".tdg-identity")).to_have_text("left")
    viewer.get_by_role("button", name="Hide", exact=True).click()
    expect(viewer.locator(".tdg-counts")).to_contain_text("3/4 objects")
    viewer.get_by_role("button", name="Show hidden").click()
    viewer.get_by_role("button", name="Collapse", exact=True).first.click()
    viewer.get_by_role("button", name="Expand", exact=True).first.click()
    expect(viewer.locator(".tdg-counts")).to_contain_text("5/5 links")
    viewer.get_by_role("combobox", name="Arrows").select_option("child_to_parent")
    viewer.get_by_role("combobox", name="Layout").select_option("timeline")
    viewer.get_by_role("button", name="Back", exact=True).click()
    expect(viewer.locator(".tdg-counts")).to_contain_text("1/5 links")
    viewer.locator(".tdg-range").press("Home")
    viewer.get_by_role("button", name="Step", exact=True).click()
    expect(viewer.locator(".tdg-counts")).to_contain_text("1/4 objects")
    viewer.get_by_role("button", name="Step", exact=True).click()
    expect(viewer.locator(".tdg-time")).to_contain_text("00:00:07.400")
    viewer.get_by_role("button", name="Reset view", exact=True).click()
    viewer.locator(".tdg-search").fill("lineage_")
    expect(viewer.locator(".tdg-records [data-id]")).to_have_count(5)
    viewer.locator(".tdg-records [data-id]").last.press("Enter")
    expect(viewer.locator(".tdg-identity")).to_have_text("lineage_4")
    button.click()
    assert requests == [initial], requests

    # Delay the explicit response while another item takes focus.
    page.evaluate("showNodeInfo(graphSnapshot.elements.nodes[0].data)")
    with page.expect_request("**/api/dag/v2/object/source"):
        page.locator("[data-details]").click()
    page.evaluate("showNodeInfo(graphSnapshot.elements.nodes[1].data)")
    with page.expect_response("**/api/dag/v2/object/source"):
        pending.pop().fulfill(json={"display_label": "stale response"})
    with page.expect_request("**/api/dag/v2/object/left"):
        page.locator("[data-details]").click()
    pending.pop().fulfill(status=403, json={"detail": "Denied"})
    expect(page.locator("#graph-mode-status")).to_contain_text("403")
    expect(page.locator("#node-info-content")).not_to_contain_text("stale response")
    assert requests == [
        initial, ("GET", "/api/dag/v2/object/source", ""), ("GET", "/api/dag/v2/object/left", "")
    ], requests

    # Host remounts must clear state and never rewrite the opened view.
    for mode in ("themed", "svg"):
        page.evaluate(
            """mode => {
                const host = document.getElementById('graph-browser');
                host.hidden = false;
                window.sample = TapDBGraphBrowser.mount(host, graphSnapshot, {
                    renderer: mode === 'svg' ? TapDBGraphRenderers.svg : TapDBGraphRenderers.cytoscape,
                    theme: {accent: '#8a2376'},
                    saved: Object.freeze({arrow_direction: 'child_to_parent'}),
                });
            }""", mode
        )
        expect(viewer.locator(".tdg-identity")).to_have_text("00:Tube/a.1")
        expect(viewer.locator(".tdg-fields")).to_contain_text("source")
        expect(viewer.locator(".tdg-fields")).to_contain_text("Revision")
        expect(viewer.get_by_role("combobox", name="Arrows")).to_have_value("child_to_parent")
        viewer.get_by_role("combobox", name="Arrows").select_option("parent_to_child")
        viewer.get_by_role("button", name="Reset to saved").click()
        expect(viewer.get_by_role("combobox", name="Arrows")).to_have_value("child_to_parent")
        assert page.evaluate("sample.select('lineage_4')")
        expect(viewer.locator(".tdg-fields")).to_contain_text("fixture")
        expect(viewer.locator(".tdg-fields")).not_to_contain_text("Revision")
        assert page.evaluate("sample.trace('source', 'children').length") == 2
    page.evaluate("sample.destroy()")
    graph["elements"] = {"nodes": [], "edges": []}
    graph["warnings"] = []
    page.evaluate("loadGraph()")
    expect(page.locator("#graph-truncation")).to_contain_text("Partial")
    button.click()
    expect(viewer.locator(".tdg-warnings")).to_contain_text("Partial")
    assert len(requests) == 4 and requests[-1] == initial, requests
    assert not errors, errors
    print(browser.browser_type.name, browser.version, "PASS", requests, flush=True)
    context.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--static", type=Path, default=STATIC)
    args = parser.parse_args()
    with sync_playwright() as pw:
        for engine in (pw.chromium, pw.firefox, pw.webkit):
            browser = engine.launch()
            try:
                exercise(browser, args.static, args.assets)
            finally:
                browser.close()


if __name__ == "__main__":
    main()
