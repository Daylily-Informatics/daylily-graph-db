"""Offline characterization of the snapshots a graph host hands to the browser."""

from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest

import daylily_tapdb.federation as federation
from daylily_tapdb.services.graph_errors import relationship_error
from daylily_tapdb.web.dag_v2 import DagV2Limits, _manifest_for


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _labels(monkeypatch):
    # Plain words stand for records in memory. No identities are minted here.
    def parse_label(value, *, spec_version):
        if not value or spec_version != "2.0.0":
            raise ValueError("Missing fixture label or declaration")
        return SimpleNamespace(canonical=value)

    monkeypatch.setattr(federation, "parse_euid", parse_label)


def _record(label, **fields):
    return {
        "data": {
            "service_id": "catalog",
            "id": label,
            "euid": label,
            "euid_spec_version": "2.0.0",
            **fields,
        }
    }


def _shared(**changes):
    node = _record(
        "pool",
        tenant_id="team",
        record_type="instance",
        record_revision=3,
        properties={"size": 2},
        graph_issues=[],
    )
    node["data"].update(changes)
    return node


def _graph(*nodes, edges=(), owner="catalog"):
    return {
        "meta": {
            "contract": "dag:v2",
            "service_id": owner,
            "graph_revision": "a" * 64,
            "truncated": False,
            "truncation_reason": None,
        },
        "elements": {"nodes": list(nodes), "edges": list(edges)},
    }


def test_identical_duplicates_retain_one_node_with_its_issue():
    issue = relationship_error("unavailable_endpoint")
    nodes, _ = federation.DagV2FederationClient._validate_graph(
        _graph(_shared(graph_issues=[issue]), _shared(graph_issues=[issue])),
        service_id="catalog",
    )
    assert nodes == [_shared(graph_issues=[issue])]


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param(
            {"graph_issues": [relationship_error("unavailable_endpoint")]},
            id="diagnostic-only",
        ),
        pytest.param({"tenant_id": "other"}, id="tenant"),
        pytest.param({"record_revision": 4}, id="revision"),
        pytest.param({"properties": {"size": 3}}, id="payload"),
    ],
)
def test_different_duplicate_stops_traversal_within_one_owner_reply(changes):
    nodes, edges = federation.DagV2FederationClient._validate_graph(
        _graph(
            _shared(),
            _shared(**changes),
            _record("child"),
            edges=[_record("lineage", source="pool", target="child")],
        ),
        service_id="catalog",
    )
    pool = next(node["data"] for node in nodes if node["data"]["id"] == "pool")
    assert pool["traversal_boundary"]["code"] == "conflicting_node_response"
    assert pool["expandable"] is False
    assert pool["properties"] == {}
    assert edges == []


def test_wrong_owner_is_a_contract_failure_even_for_an_existing_label():
    with pytest.raises(federation.FederationContractError, match="service_id mismatch"):
        federation.DagV2FederationClient._validate_graph(
            _graph(_shared(), _shared(service_id="other")), service_id="catalog"
        )


@pytest.mark.anyio
async def test_overlapping_neighborhoods_stop_on_a_diagnostic_difference_alone():
    """Two authorized branches reach the same pool with different diagnostics."""
    refs = [
        {
            "target_service_id": "catalog",
            "target_object_euid": side,
            "target_euid_spec_version": "2.0.0",
            "external_reference_euid": f"{side}_reference",
            "external_reference_euid_spec_version": "2.0.0",
            "lineage_euid": f"{side}_assertion",
            "lineage_euid_spec_version": "2.0.0",
            "relationship_type": "references",
        }
        for side in ("left", "right")
    ]
    replies = {
        "source": _graph(
            _record("source", service_id="origin", external_refs=refs),
            owner="origin",
        ),
        "left": _graph(
            _record("left"),
            _shared(),
            _record("child"),
            edges=[
                _record("first", source="left", target="pool"),
                _record("descendant", source="pool", target="child"),
            ],
        ),
        "right": _graph(
            _record("right"),
            _shared(graph_issues=[relationship_error("unavailable_endpoint")]),
            edges=[_record("second", source="right", target="pool")],
        ),
    }
    transport = create_autospec(federation.DagV2Transport, instance=True)
    transport.manifest.side_effect = lambda target: _manifest_for(
        service_id=target.service_id,
        display_name=target.service_id,
        limits=DagV2Limits(max_depth=8, max_nodes=1_000, max_search_page_size=100),
    ).to_dict()
    transport.graph.side_effect = lambda target, *, euid, depth, max_nodes: replies[
        euid
    ]
    client = federation.DagV2FederationClient(
        [
            federation.DagServiceTarget(owner, f"https://{owner}.example")
            for owner in ("origin", "catalog")
        ],
        transport,
    )

    result = await client.graph(
        federation.FederatedObjectKey("origin", "source"), mode="partial"
    )

    nodes = {row["data"]["id"]: row["data"] for row in result["elements"]["nodes"]}
    assert set(nodes) == {
        "origin::source",
        "catalog::left",
        "catalog::right",
        "catalog::pool",
    }
    boundary = nodes["catalog::pool"]["traversal_boundary"]
    assert boundary["code"] == "conflicting_node_response"
    assert result["meta"]["partial"] is True
    assert result["meta"]["node_errors"] == 1
    assert [warning["reason"] for warning in result["warnings"]] == [boundary["code"]]
