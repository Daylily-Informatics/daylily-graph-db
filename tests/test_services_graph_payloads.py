from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

import daylily_tapdb.services as services
import daylily_tapdb.services.graph_payloads as graph_payloads


class _Related:
    def filter_by(self, **_values):
        return self

    def all(self):
        return []


def test_only_dag_v2_payload_builders_are_exported() -> None:
    assert not hasattr(graph_payloads, "build_graph_payload")
    assert not hasattr(graph_payloads, "build_object_detail_payload")
    assert not hasattr(services, "build_graph_payload")
    assert not hasattr(services, "build_object_detail_payload")
    assert services.__all__ == [
        "DagV2GraphContractError",
        "build_graph_v2_payload",
        "build_object_detail_v2_payload",
        "build_visible_graph_v2_payload",
        "find_object_by_euid",
        "search_external_reference_sources",
        "search_objects",
    ]


def test_v2_object_payload_has_both_canonical_discovery_collections() -> None:
    obj = SimpleNamespace(
        euid_spec_version=None,
        uid=1,
        euid="persisted-object",
        name="Persisted object",
        category="content",
        type="specimen",
        subtype="sample",
        version="1.0",
        tenant_id=None,
        domain_code="Z",
        issuer_app_code="daylily-tapdb",
        json_addl={"properties": {}},
        created_dt=datetime(2026, 9, 4, tzinfo=UTC),
        modified_dt=None,
        parent_of_lineages=_Related(),
        child_of_lineages=_Related(),
    )
    payload = graph_payloads.build_object_detail_v2_payload(
        obj, record_type="instance", service_id="catalog"
    )
    assert payload["service_id"] == "catalog"
    assert payload["external_refs"] == []
    assert payload["external_identifiers"] == []
    assert "href" not in payload
    assert "graph_href" not in payload


def test_visible_graph_v2_is_lineage_only_bounded_and_deterministic() -> None:
    parent = SimpleNamespace(
        euid_spec_version=None,
        uid=2,
        euid="persisted-parent",
        name="Parent",
        category="content",
        type="specimen",
        subtype="sample",
        version="1.0",
        tenant_id=None,
        domain_code="Z",
        issuer_app_code="daylily-tapdb",
        json_addl={"properties": {}},
        created_dt=datetime(2026, 9, 4, tzinfo=UTC),
        modified_dt=None,
        parent_of_lineages=_Related(),
        child_of_lineages=_Related(),
        is_deleted=False,
    )
    child = SimpleNamespace(
        **{
            **parent.__dict__,
            "uid": 1,
            "euid": "persisted-child",
            "name": "Child",
        }
    )
    lineage = SimpleNamespace(
        euid_spec_version=None,
        uid=3,
        euid="persisted-lineage",
        parent_instance=parent,
        child_instance=child,
        relationship_type="contains",
        tenant_id=None,
        domain_code="Z",
        issuer_app_code="daylily-tapdb",
        json_addl={"properties": {}},
        created_dt=datetime(2026, 9, 4, tzinfo=UTC),
        is_deleted=False,
    )

    payload = graph_payloads.build_visible_graph_v2_payload(
        [parent, child],
        [lineage],
        service_id="catalog",
        max_nodes=10,
        max_edges=10,
        snapshot_at=datetime(2026, 9, 4, tzinfo=UTC),
    )

    assert payload["meta"] == {
        "contract": "dag:v2",
        "service_id": "catalog",
        "query_mode": "visible_scope",
        "blocked_relationships": 0,
        "node_errors": 0,
        "partial": False,
        "unsupported_external_references": 0,
        "graph_revision": payload["meta"]["graph_revision"],
        "snapshot_at": "2026-09-04T00:00:00+00:00",
        "truncated": False,
        "truncation_reason": None,
        "effective_limits": {
            "max_depth": None,
            "max_nodes": 10,
            "max_edges": 10,
        },
    }
    assert [node["data"]["euid"] for node in payload["elements"]["nodes"]] == [
        "persisted-child",
        "persisted-parent",
    ]
    edge = payload["elements"]["edges"][0]["data"]
    assert edge["euid"] == "persisted-lineage"
    assert edge["relationship_type"] == "contains"
    assert edge["source"] == "persisted-parent"
    assert edge["target"] == "persisted-child"
    assert edge["presentation"]["assertion_provenance"] == (
        "tapdb.lineage:persisted-lineage"
    )


def test_visible_graph_v2_reports_bounds() -> None:
    rows = [
        SimpleNamespace(
            euid_spec_version=None,
            uid=index,
            euid=f"persisted-{index}",
            name=f"Object {index}",
            category="content",
            type="specimen",
            subtype="sample",
            version="1.0",
            tenant_id=None,
            domain_code="Z",
            issuer_app_code="daylily-tapdb",
            json_addl={"properties": {}},
            created_dt=None,
            modified_dt=None,
            parent_of_lineages=_Related(),
            child_of_lineages=_Related(),
            is_deleted=False,
        )
        for index in (1, 2)
    ]
    payload = graph_payloads.build_visible_graph_v2_payload(
        rows,
        [],
        service_id="catalog",
        max_nodes=1,
        max_edges=1,
    )
    assert payload["meta"]["truncated"] is True
    assert payload["meta"]["truncation_reason"] == "max_nodes"


def test_rooted_graph_omits_deleted_endpoints_without_mutating_history() -> None:
    root = SimpleNamespace(
        euid_spec_version=None,
        uid=1,
        euid="persisted-root",
        name="Root",
        category="content",
        type="specimen",
        subtype="sample",
        version="1.0",
        tenant_id=None,
        domain_code="Z",
        issuer_app_code="daylily-tapdb",
        json_addl={"properties": {}},
        created_dt=None,
        modified_dt=None,
        parent_of_lineages=[],
        child_of_lineages=[],
        is_deleted=False,
    )
    deleted = SimpleNamespace(
        **{
            **root.__dict__,
            "uid": 2,
            "euid": "persisted-deleted",
            "is_deleted": True,
            "json_addl": {"properties": {"object_euid": "retired-display-value"}},
        }
    )
    lineage = SimpleNamespace(
        euid_spec_version=None,
        euid="persisted-edge",
        parent_instance=root,
        child_instance=deleted,
        is_deleted=False,
    )
    root.parent_of_lineages = [lineage]
    payload = graph_payloads.build_graph_v2_payload(
        root,
        record_type="instance",
        service_id="catalog",
        depth=2,
        max_nodes=10,
    )
    assert [node["data"]["euid"] for node in payload["elements"]["nodes"]] == [
        root.euid
    ]
    assert payload["elements"]["edges"] == []
    assert deleted.is_deleted is True and lineage.is_deleted is False
    assert deleted.json_addl["properties"]["object_euid"] == "retired-display-value"


def test_service_allowlist_preserves_shared_lineage_without_widening_single_tenant():
    from daylily_tapdb.security_context import configured_graph_tenant_scope

    tenant_a = "00000000-0000-0000-0000-000000000001"
    tenant_b = "00000000-0000-0000-0000-000000000002"
    scope = configured_graph_tenant_scope(
        {"tenant_id": tenant_a, "additional_tenant_ids": [tenant_b]}
    )
    assert scope == frozenset({tenant_a, tenant_b, None})
    assert configured_graph_tenant_scope({"tenant_id": tenant_a}) is None
    common = {
        "domain_code": "Z",
        "issuer_app_code": "daylily-tapdb",
        "json_addl": {"properties": {}},
    }
    root = SimpleNamespace(**common, tenant_id=tenant_a)
    child = SimpleNamespace(**common, tenant_id=tenant_b)
    lineage = SimpleNamespace(**common, tenant_id=None)
    graph_payloads._validate_lineage_scope(root, lineage, child, scope)
    with pytest.raises(graph_payloads.DagV2GraphContractError, match="Cross-tenant"):
        graph_payloads._validate_lineage_scope(root, lineage, child)
    child.tenant_id = "00000000-0000-0000-0000-000000000003"
    with pytest.raises(graph_payloads.DagV2GraphContractError, match="outside"):
        graph_payloads._validate_lineage_scope(root, lineage, child, scope)
    child.tenant_id, child.issuer_app_code = tenant_b, "other-owner"
    with pytest.raises(graph_payloads.DagV2GraphContractError, match="Cross-domain"):
        graph_payloads._validate_lineage_scope(root, lineage, child, scope)


def test_deep_visible_chain_does_not_depend_on_python_recursion_limit():
    import sys

    count = sys.getrecursionlimit() + 1
    nodes = [{"data": {"id": str(i)}} for i in range(count)]
    edges = [
        {"data": {"source": str(i), "target": str(i + 1)}} for i in range(count - 1)
    ]
    graph_payloads._assert_acyclic(nodes, edges)
    edges.append({"data": {"source": str(count - 1), "target": "0"}})
    with pytest.raises(graph_payloads.DagV2GraphContractError, match="Cycle"):
        graph_payloads._assert_acyclic(nodes, edges)
