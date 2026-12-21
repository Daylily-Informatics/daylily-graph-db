"""Two-owner combined search with the fixture transport and native issued identities."""

from datetime import UTC, datetime

import pytest

from daylily_tapdb.external_references import (
    ExternalLinkSpec,
    ExternalReferenceService,
    TapDBObjectTarget,
)
from daylily_tapdb.factory import InstanceFactory
from daylily_tapdb.federation import (
    DagV2FederationClient,
    FederationContractError,
    FederationLimits,
    FederationOperationError,
)
from daylily_tapdb.services.combined_search import (
    CombinedSearchRequest,
    search_combined,
)
from daylily_tapdb.templates.manager import TemplateManager
from tests.test_federation_v10 import FakeTransport, _manifest, _ref, _targets
from tests.test_federation_v10 import _persisted_euids as _persisted_euids
from tests.test_integrity_v11 import connection, create
from tests.test_integrity_v11 import db as db


def _bridge(target, euid, name, *, depth=1, source="source"):
    return dict(
        _ref(target, euid, name),
        source_euid=source,
        source_euid_spec_version="1.0.1",
        source_revision=1,
        external_reference_revision=1,
        lineage_revision=1,
        depth=depth,
        external_reference_euid="shared",
    )


def _query(**changes):
    return CombinedSearchRequest.model_validate(
        {
            "root_euid": "root",
            "direction": "parent_to_child",
            "max_depth": 4,
            "limit": 2,
            "filters": [
                {"key": "qc", "path": ["status"], "op": "eq", "value": "passed"}
            ],
            **changes,
        }
    )


class _Owners(FakeTransport):
    def __init__(self):
        super().__init__()
        self.scope = "fixture-reader"
        self.manifests = {s: _manifest(s) for s in ("alpha", "beta", "gamma")}
        self.caps = {
            s: dict(
                contract="dag:combined:v1",
                service_id=s,
                max_page_size=2,
                max_depth=4,
                max_nodes=100,
                max_edges=100,
            )
            for s in self.manifests
        }
        self.links = {
            "root": [
                _bridge("beta", "remote", "first"),
                _bridge("beta", "remote", "second", source="second-source", depth=2),
            ],
            "remote": [_bridge("alpha", "root", "return")],
        }
        self.rows = {"root": ["one"], "remote": ["remote", "two", "three"]}
        self.failing = set()
        self.blocked = {}

    def combined_scope(self, target):
        return self.scope

    async def combined_capabilities(self, target):
        return self.caps[target.service_id]

    async def combined_search(self, target, *, request):
        query = CombinedSearchRequest.model_validate(request)
        self.calls.append(("combined", target.service_id, query))
        if target.service_id in self.failing:
            raise TimeoutError("private details")
        root = query.root_euid
        refs = self.links.get(root, [])
        rows = self.rows[root]
        start = int(query.cursor) if query.cursor else 0
        end = start + query.limit
        items = [
            dict(
                uid=i + 1,
                service=target.service_id,
                euid=row,
                euid_spec_version="1.0.1",
                record_type="instance",
                record_revision=1,
                depth=0 if row == root else 1,
            )
            for i, row in enumerate(rows)
            if start <= i < end
        ]
        return {
            "meta": dict(
                contract="dag:combined:v1",
                service_id=target.service_id,
                root_euid=root,
                root_euid_spec_version="1.0.1",
                root_tenant_id=None,
                owner_revision="b" * 64,
                root_revision=1,
            ),
            "items": items,
            "page": dict(
                limit=query.limit,
                returned=len(items),
                next_cursor=str(end) if end < len(rows) else None,
            ),
            "traversal": dict(
                visited=4,
                edges=3,
                truncated=False,
                reason=None,
                assertions=refs,
                blocked_references=self.blocked.get(root, []),
            ),
        }


def _client(transport, **limits):
    return DagV2FederationClient(
        _targets(*transport.manifests), transport, limits=FederationLimits(**limits)
    )


@pytest.mark.anyio
async def test_federated_unconsumed_buffer_remote_page_and_scope():
    transport = _Owners()
    client = _client(transport)
    params = {"service_id": "alpha", "request": _query()}
    first = await client.combined_search(**params)
    assert [item["global_id"] for item in first["items"]] == [
        "alpha::one",
        "beta::remote",
    ]
    assert first["meta"]["jumps"] == 1
    assert len(first["assertions"]) == 3
    assert not first["meta"]["partial"] and not first["meta"]["truncated"]
    cursor = first["page"]["next_cursor"]
    transport.scope = "other-reader"
    with pytest.raises(FederationContractError):
        await client.combined_search(**params, continuation=cursor)
    transport.scope = "fixture-reader"
    with pytest.raises(FederationContractError):
        await client.combined_search(**params, continuation=cursor)
    cursor = (await client.combined_search(**params))["page"]["next_cursor"]
    with pytest.raises(FederationContractError):
        await client.combined_search(
            service_id="alpha", request=_query(category="other"), continuation=cursor
        )
    transport.calls.clear()
    cursor = (await client.combined_search(**params))["page"]["next_cursor"]
    second = await client.combined_search(**params, continuation=cursor)
    assert [item["global_id"] for item in second["items"]] == [
        "beta::two",
        "beta::three",
    ]
    assert second["page"]["next_cursor"] is None
    calls = [c[2] for c in transport.calls if c[0] == "combined"]
    assert [q.cursor for q in calls] == [None, None, "2"]
    assert calls[-1].max_depth == 3 and calls[-1].include_root
    assert calls[-1].filters == params["request"].filters
    with pytest.raises(FederationContractError):
        await client.combined_search(**params, continuation=cursor)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure", ["timeout", "unsupported", "unadmitted", "manifest"]
)
async def test_explicit_partial_distinct_from_no_matches_or_truncation(failure):
    transport = _Owners()
    transport.rows["root"] = []
    if failure == "timeout":
        transport.failing.add("beta")
    elif failure == "unsupported":
        transport.caps["beta"]["contract"] = "other"
    elif failure == "unadmitted":
        del transport.manifests["beta"]
    else:
        transport.fail.add(("manifest", "beta"))
    client = _client(transport)
    with pytest.raises(FederationOperationError):
        await client.combined_search(service_id="alpha", request=_query())
    partial = await client.combined_search(
        service_id="alpha", request=_query(), mode="partial"
    )
    assert not partial["items"] and partial["meta"]["partial"]
    assert not partial["meta"]["truncated"] and not partial["page"]["next_cursor"]
    assert partial["warnings"][0]["service_id"] == "beta"
    assert "private details" not in repr(partial)
    transport.failing.add("alpha")
    with pytest.raises(FederationOperationError):
        await client.combined_search(
            service_id="alpha", request=_query(), mode="partial"
        )


@pytest.mark.anyio
async def test_owner_page_limits_budgets_and_conflicting_assertions():
    transport = _Owners()
    transport.caps["beta"]["max_page_size"] = 1
    client = _client(transport)
    result = await client.combined_search(service_id="alpha", request=_query(limit=4))
    assert len(result["items"]) == 4
    assert not result["page"]["next_cursor"]
    assert [c[2].limit for c in transport.calls if c[0] == "combined"] == [2, 1, 1, 1]
    bounded = await client.combined_search(
        service_id="alpha", request=_query(max_nodes=4)
    )
    assert bounded["meta"]["truncated_reasons"] == ["max_nodes"]
    assert not bounded["meta"]["partial"]
    transport.links["root"].append(_bridge("gamma", "third", "another"))
    limited = await _client(transport, max_external_jumps=1).combined_search(
        service_id="alpha", request=_query()
    )
    assert limited["meta"]["truncated_reasons"] == ["max_external_jumps"]
    transport.links["root"][1]["lineage_euid"] = "first"
    with pytest.raises(FederationContractError, match="conflicting lineage"):
        await client.combined_search(
            service_id="alpha", request=_query(), mode="partial"
        )


def test_owner_shared_reference_projection_and_boundary_root(
    db, current_reference_targets
):
    factory = InstanceFactory(TemplateManager(), domain_code="Z")
    with connection(db) as conn, conn.session_scope() as session:
        root, other = [create(session, name) for name in ("root", "peer")]
        factory.link_instances(session, root, other, "derived_from")
        session.flush()
        service = ExternalReferenceService(session)
        target = TapDBObjectTarget(
            "beta",
            current_reference_targets[0],
            target_euid_spec_version="2.0.0",
        )
        for source in (root, other):
            session.refresh(source)
            service.attach(
                source,
                ExternalLinkSpec(
                    target, "references", "fixture", datetime.now(UTC), "qualification"
                ),
                expected_source_revision=source.record_revision,
            )

        def search(**changes):
            query = _query(root_euid=root.euid, filters=[], **changes)
            return search_combined(session, request=query, service_name="alpha")

        assert "assertions" not in search()["traversal"]
        result = search(project_references=True, category="unmatched")
        assert not result["items"]
        refs = result["traversal"]["assertions"]
        assert [ref["depth"] for ref in refs] == [1, 2]
        assert len({ref["external_reference_euid"] for ref in refs}) == 1
        assert len({ref["lineage_euid"] for ref in refs}) == 2
        assert not search(project_references=True, relationship_types=["derived_from"])[
            "traversal"
        ]["assertions"]
        assert not search(direction="child_to_parent", project_references=True)[
            "traversal"
        ]["assertions"]
        # Two sources at depth one can assert the same reference already
        # seen at depth one. Reaching the node limit must preserve both links.
        third = create(session, "another source")
        factory.link_instances(session, root, third, "derived_from")
        session.flush()
        session.refresh(third)
        service.attach(
            third,
            ExternalLinkSpec(
                target, "references", "fixture", datetime.now(UTC), "qualification"
            ),
            expected_source_revision=third.record_revision,
        )
        full = search(project_references=True, max_nodes=4)["traversal"]
        assert full["visited"] == 4 and not full["truncated"]
        assert len(full["assertions"]) == 3
        page = search(include_root=True, max_depth=0)
        assert [obj["euid"] for obj in page["items"]] == [root.euid]


@pytest.mark.anyio
async def test_unknown_reference_boundary_cannot_claim_complete_results():
    transport = _Owners()
    transport.blocked["root"] = [
        dict(
            code="unsupported_external_reference",
            lineage_euid="blocked",
            lineage_euid_spec_version="1.0.1",
        )
    ]
    client = _client(transport)
    with pytest.raises(FederationOperationError, match="unsupported external"):
        await client.combined_search(service_id="alpha", request=_query())
    result = await client.combined_search(
        service_id="alpha", request=_query(), mode="partial"
    )
    assert (
        result["meta"]["partial"] and result["warnings"][0]["lineage_euid"] == "blocked"
    )


@pytest.mark.anyio
@pytest.mark.parametrize("later_page", [False, True])
@pytest.mark.parametrize("first_depth", [1, 3])
async def test_convergent_roots_use_shortest_distance_before_return(
    later_page, first_depth
):
    class Converging(_Owners):
        async def combined_search(self, target, *, request):
            reply = await super().combined_search(target, request=request)
            for row in reply["items"]:
                if row["euid"] == "shared-result":
                    row["uid"] = 3
                    row["depth"] = (
                        first_depth
                        if request["root_euid"] == "left"
                        else 4 - first_depth
                    )
            return reply

    owners = Converging()
    owners.links["root"] = [
        _bridge("beta", "left", "first"),
        _bridge("beta", "right", "second"),
    ]
    owners.rows = {
        "root": [],
        "left": ["shared-result"],
        "right": ["right", "shared-result"] if later_page else ["shared-result"],
    }
    client = _client(owners)
    params = dict(service_id="alpha", request=_query(limit=1))
    page = await client.combined_search(**params)
    assert [(item["euid"], item["depth"]) for item in page["items"]] == [
        ("shared-result", 2)
    ]
    assert len(page["assertions"]) == 2
    if later_page:
        # A longer path cannot improve an already minimal result.
        assert any(c[2].cursor for c in owners.calls if c[0] == "combined") == (
            first_depth == 3
        )
    remaining = []
    while token := page["page"]["next_cursor"]:
        page = await client.combined_search(**params, continuation=token)
        remaining.extend(row["euid"] for row in page["items"])
    assert remaining == (["right"] if later_page else [])


@pytest.mark.anyio
async def test_duplicate_conflicts_scope_and_input_shape():
    transport = _Owners()
    client = _client(transport, search_limit=3)
    with pytest.raises(ValueError, match="federation limits"):
        await client.combined_search(service_id="alpha", request=_query(limit=4))
    with pytest.raises(ValueError, match="without a local cursor"):
        await client.combined_search(service_id="alpha", request=_query(cursor="local"))
    with pytest.raises(ValueError, match="mode"):
        await client.combined_search(
            service_id="alpha", request=_query(), mode="automatic"
        )
    with pytest.raises(FederationContractError, match="combined transport"):
        await DagV2FederationClient(_targets("alpha"), FakeTransport()).combined_search(
            service_id="alpha", request=_query()
        )
    transport.scope = ""
    with pytest.raises(FederationContractError, match="caller scope"):
        await client.combined_search(service_id="alpha", request=_query())
    transport.scope = "reader"
    transport.rows["remote"] = ["one", "one"]
    with pytest.raises(FederationContractError, match="conflicting duplicate"):
        await client.combined_search(service_id="alpha", request=_query())


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["strict", "partial"])
async def test_owner_timeout_after_first_page(mode):
    owners = _Owners()
    client = _client(owners)
    params = dict(service_id="alpha", request=_query(), mode=mode)
    first = await client.combined_search(**params)
    owners.failing.add("beta")
    page = client.combined_search(**params, continuation=first["page"]["next_cursor"])
    if mode == "strict":
        with pytest.raises(FederationOperationError, match="beta"):
            await page
    else:
        result = await page
        assert [item["global_id"] for item in result["items"]] == ["beta::two"]
        assert result["meta"]["partial"] and not result["page"]["next_cursor"]
        assert result["warnings"][0]["service_id"] == "beta"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "corruption",
    [
        "identity",
        "missing",
        "order",
        "cursor",
        "count",
        "tenant",
        "direction",
        "provenance",
        "limit",
    ],
)
async def test_partial_mode_rejects_conflicting_owner_evidence(corruption):
    class Inconsistent(_Owners):
        async def combined_search(self, target, *, request):
            data = await super().combined_search(target, request=request)
            if target.service_id == "alpha":
                if corruption == "direction":
                    data["traversal"]["assertions"][0]["relationship_type"] = (
                        "unrequested"
                    )
                if corruption == "provenance":
                    data["traversal"]["assertions"][0]["assertion_provenance"] = ""
                if corruption == "tenant":
                    data["traversal"]["assertions"][0]["target_tenant_id"] = "different"
                if corruption == "limit":
                    data["traversal"]["visited"] = request["max_nodes"] + 1
            if target.service_id == "beta" and request["cursor"]:
                if corruption == "identity":
                    data["meta"]["service_id"] = "gamma"
                if corruption == "missing":
                    del data["meta"]
                if corruption == "order":
                    data["items"][0]["uid"] = 1
                if corruption == "cursor":
                    data["page"]["next_cursor"] = request["cursor"]
                if corruption == "count":
                    data["page"]["returned"] = 0
            return data

    obj = Inconsistent()
    query = _query(relationship_types=[obj.links["root"][0]["relationship_type"]])
    client = _client(obj)
    with pytest.raises(FederationContractError):
        first = await client.combined_search(
            service_id="alpha", request=query, mode="partial"
        )
        await client.combined_search(
            service_id="alpha",
            request=query,
            mode="partial",
            continuation=first["page"]["next_cursor"],
        )


@pytest.mark.anyio
async def test_owner_truncation_is_distinct_from_remote_failure():
    class Truncated(_Owners):
        async def combined_search(self, target, *, request):
            data = await super().combined_search(target, request=request)
            data["traversal"].update(truncated=True, reason="max_depth")
            return data

    result = await _client(Truncated()).combined_search(
        service_id="alpha", request=_query()
    )
    assert result["meta"]["truncated_reasons"] == ["max_depth"]
    assert not result["meta"]["partial"]
