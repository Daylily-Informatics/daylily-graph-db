"""Federation contract cases. Transport labels are plain words, never issued IDs."""

from pathlib import Path

import pytest

from daylily_tapdb.federation import (
    FederatedObjectKey,
    FederationContractError,
    FederationOperationError,
    StaleContinuationError,
)
from daylily_tapdb.revisions import RevisionConflict
from daylily_tapdb.services.saved_federation import (
    RecallDefinition,
    RecallParameters,
    recall,
)
from tests.test_combined_federation import _bridge, _client, _Owners, _query
from tests.test_federation_v10 import _graph, _node, _ref
from tests.test_federation_v10 import _persisted_euids as _persisted_euids


@pytest.mark.anyio
async def test_three_owner_graph_preserves_evidence_and_safe_coverage():
    class Fleet(_Owners):
        async def graph(self, target, **kwargs):
            if target.service_id == "beta":
                raise PermissionError("private destination")
            if target.service_id == "gamma":
                raise FileNotFoundError("private destination")
            return await super().graph(target, **kwargs)

    owners = Fleet()
    refs = [
        dict(
            _ref(target, "target", target),
            assertion_provenance="α" * 2048,
            source_revision=3,
            lineage_revision=2,
            external_reference_revision=1,
        )
        for target in ("beta", "gamma")
    ]
    root = _node("alpha", "root", refs=refs)
    root["data"]["record_revision"] = 3
    graph = _graph("alpha", [root])
    graph["meta"].update(truncated=True, truncation_reason="max_depth")
    owners.graphs["alpha", "root"] = graph
    client = _client(owners)
    start = FederatedObjectKey("alpha", "root")
    with pytest.raises(FederationOperationError):
        await client.graph(start)
    result = await client.graph(start, mode="partial")
    assert result["coverage"]["owners_by_outcome"] == {
        "restricted": ["beta"],
        "missing": ["gamma"],
        "truncated": ["alpha"],
    }
    assert result["coverage"]["owner_revisions"] == [
        dict(
            service_id="alpha",
            root_euid="root",
            root_revision=3,
            owner_revision=graph["meta"]["graph_revision"],
        )
    ]
    assert result["meta"]["truncation_reason"] == "max_depth"
    assert "private destination" not in repr(result)
    assert len(result["elements"]["edges"]) == 2
    for edge in result["elements"]["edges"]:
        assert edge["data"]["assertion_provenance"] == "α" * 2048
        assert edge["data"]["lineage_revision"] == 2
    with pytest.raises(FederationOperationError):
        await client.graph(FederatedObjectKey("beta", "target"), mode="partial")


@pytest.mark.anyio
async def test_three_owner_export_keeps_late_failure_and_all_page_evidence():
    class Fleet(_Owners):
        async def combined_search(self, target, *, request):
            if target.service_id == "gamma" and request["cursor"]:
                raise TimeoutError("private destination")
            payload = await super().combined_search(target, request=request)
            revisions = {"alpha": "a", "beta": "b", "gamma": "c"}
            payload["meta"]["owner_revision"] = revisions[target.service_id] * 64
            return payload

    owners = Fleet()
    owners.links["root"].append(_bridge("gamma", "third", "thirdlink"))
    owners.rows["third"] = ["third", "next", "last"]
    client = _client(owners)
    query = _query()
    first = await client.combined_search(service_id="alpha", request=query)
    assert first["coverage"]["pending_pages"]
    assert not first["coverage"]["complete"]
    with pytest.raises(FederationOperationError):
        await client.combined_export(service_id="alpha", request=query)
    result = await client.combined_export(
        service_id="alpha", request=query, mode="partial"
    )
    assert result["returned"] == 6
    assert len(result["assertions"]) == 4
    assert not result["coverage"]["pending_pages"]
    assert result["coverage"]["owners_by_outcome"] == {"unavailable": ["gamma"]}
    assert len(result["coverage"]["owner_revisions"]) == 3
    assert "private destination" not in repr(result)
    assert all(row["record_revision"] == 1 for row in result["items"])
    assert all(row["lineage_revision"] == 1 for row in result["assertions"])

    # The saved definition contains no credential or partial-mode decision.
    # Interactive and automated executions supply the same run parameters.
    import asyncio
    from contextlib import asynccontextmanager
    from uuid import uuid4

    from daylily_tapdb.services.saved_federation import recall_executor
    from daylily_tapdb.services.saved_queries import SavedQueryPrincipal

    principal = SavedQueryPrincipal(uuid4(), "owner", "reader")

    @asynccontextmanager
    async def open_client(who, service):
        assert who == principal and service == "alpha"
        yield _client(owners)

    executor = recall_executor(open_client)
    spec = {"service_id": "alpha", "request": query.model_dump(mode="json")}

    async def run(params):
        return await asyncio.to_thread(
            executor.execute, None, spec, params, principal, "alpha"
        )

    with pytest.raises(RevisionConflict):
        await run({})
    saved = await run({"mode": "partial"})
    assert saved["count_kind"] == "visible_subtotal"
    assert saved["coverage"] == result["coverage"]
    assert saved["items"] == result["items"]


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["strict", "partial"])
@pytest.mark.parametrize("change", ["root_revision", "owner_revision", "permission"])
async def test_stale_continuation_is_terminal(mode, change):
    class Fleet(_Owners):
        async def combined_search(self, target, *, request):
            payload = await super().combined_search(target, request=request)
            if request["cursor"]:
                if change == "permission":
                    raise PermissionError("private destination")
                payload["meta"][change] = 2 if change == "root_revision" else "f" * 64
            return payload

    client = _client(Fleet())
    params = dict(service_id="alpha", request=_query(), mode=mode)
    first = await client.combined_search(**params)
    cursor = first["page"]["next_cursor"]
    with pytest.raises(StaleContinuationError):
        await client.combined_search(**params, continuation=cursor)
    with pytest.raises(FederationContractError):
        await client.combined_search(**params, continuation=cursor)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("depth", "additional_edge", "reason"),
    [(4, False, None), (4, True, "max_edges"), (1, True, "max_depth")],
)
async def test_last_edge_enters_an_owner_at_depth_zero(depth, additional_edge, reason):
    class OneJump(_Owners):
        async def combined_search(self, target, *, request):
            page = await super().combined_search(target, request=request)
            if target.service_id == "alpha":
                page["traversal"].update(visited=2, edges=1)
            else:
                # The owner's normal depth-zero lookahead distinguishes an
                # exact fit from a qualifying edge beyond the frontier.
                assert request["max_depth"] == 0 and request["include_root"]
                page["traversal"].update(
                    visited=1,
                    edges=0,
                    truncated=additional_edge,
                    reason="max_depth" if additional_edge else None,
                )
            return page

    owners = OneJump()
    owners.links["root"] = owners.links["root"][:1]
    owners.links["remote"] = []
    owners.rows["root"] = []
    owners.rows["remote"] = ["remote"]
    query = RecallDefinition(
        service_id="alpha", request=_query(max_depth=depth, max_edges=1)
    )
    client = _client(owners)
    if reason is None:
        strict = await recall(client, query, RecallParameters())
        assert strict["count_kind"] == "total" and strict["returned"] == 1
        assert strict["coverage"]["complete"]
    else:
        with pytest.raises(RevisionConflict):
            await recall(client, query, RecallParameters())
    result = await recall(client, query, RecallParameters(mode="partial"))
    assert result["meta"]["edges"] == 1
    assert result["count_kind"] == ("visible_subtotal" if reason else "total")
    assert result["coverage"]["owners_by_outcome"] == (
        {"truncated": ["beta"]} if reason else {}
    )
    expected = [reason] if reason else []
    assert result["coverage"]["truncated_reasons"] == expected
    assert result["receipts"][-1]["truncated_reasons"] == expected


@pytest.mark.anyio
@pytest.mark.parametrize("invalid", ["service", "local_cursor", "limit", "mode"])
async def test_rejected_page_input_retires_the_walk(invalid):
    client = _client(_Owners(), search_limit=2)
    params = {"service_id": "alpha", "request": _query()}
    first = await client.combined_search(**params)
    cursor = first["page"]["next_cursor"]
    assert cursor
    invalid_params = {
        "service": {"service_id": "unregistered"},
        "local_cursor": {"request": _query(cursor="owner-page")},
        "limit": {"request": _query(limit=3)},
        "mode": {"mode": "other"},
    }[invalid]
    with pytest.raises(ValueError):
        await client.combined_search(**(params | invalid_params), continuation=cursor)
    with pytest.raises(StaleContinuationError):
        await client.combined_search(**params, continuation=cursor)


def test_recall_form_discards_late_responses_and_labels_the_completed_run():
    """Render the actual template and script against an in-memory saved-query API."""
    jinja = pytest.importorskip("jinja2")
    sync_api = pytest.importorskip("playwright.sync_api")
    gui = Path(__file__).resolve().parents[1] / "daylily_tapdb" / "gui"
    template = jinja.Environment(
        loader=jinja.DictLoader(
            {
                "base.html": "{% block content %}{% endblock %}",
                "search.html": (gui / "templates" / "search.html").read_text(),
            }
        ),
        autoescape=True,
    ).get_template("search.html")
    html = template.render(
        query={}, recall_enabled=True, tapdb_gui_url=lambda request, path: path
    )
    with sync_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except sync_api.Error as exc:
            pytest.skip(f"Playwright Chromium is unavailable: {exc}")
        try:
            page = browser.new_page()
            page.route(
                "**/*", lambda route: route.fulfill(body=html, content_type="text/html")
            )
            page.goto("https://fixture.invalid/search")
            page.evaluate("""() => {
                window.fetch = async () => ({ok: true, json: async () => ({items: [], page: {}})});
                window.TapdbApi = {
                  request: (url, input) => new Promise(resolve => {
                    window.finishRecall = () => resolve({
                      query_euid: "saved", query_revision: input.expected_revision,
                      result: {
                        meta: {mode: input.parameters.mode}, returned: 1,
                        items: [{service_id: "beta", euid: "remote"}],
                        coverage: {complete: true}, receipts: [], warnings: [], assertions: []
                      }
                    });
                  })
                };
            }""")
            page.add_script_tag(path=str(gui / "static" / "js" / "tapdb-search.js"))
            page.locator("summary").first.click()
            form = page.locator("#recall-search")
            form.locator("[name=euid]").fill("saved")
            form.locator("[name=revision]").fill("3")
            form.locator("button").click()
            form.locator("[name=revision]").fill("4")
            page.evaluate("finishRecall()")
            assert page.locator("#recall-status").text_content() == ""
            assert page.locator("#recall-items").is_hidden()
            form.locator("button").click()
            page.evaluate("finishRecall()")
            assert page.locator("#recall-identity").text_content() == (
                "Query saved · Revision 4 · Mode strict"
            )
            assert page.locator("#recall-items").is_visible()
            form.locator("[name=mode]").select_option("partial")
            assert page.locator("#recall-identity").is_hidden()
            assert page.locator("#recall-evidence pre").text_content() == ""
            assert page.locator("#recall-items tbody tr").count() == 0
        finally:
            browser.close()
