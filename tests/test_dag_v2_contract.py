from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from daylily_tapdb.external_references import _canonical_template_definition
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.services.graph_payloads import (
    DagV2GraphContractError,
    build_graph_v2_payload,
    build_object_detail_v2_payload,
)
from daylily_tapdb.web.dag_v2 import (
    DAG_V2_CONTRACT,
    DagV2EligibilityReason,
    DagV2Limits,
    mount_tapdb_dag_surfaces,
    validate_dag_v2_manifest,
)


class _Related:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def filter_by(self, **values):
        return _Related(
            row
            for row in self.rows
            if all(getattr(row, key, None) == value for key, value in values.items())
        )

    def all(self):
        return list(self.rows)


def _instance(
    uid: int,
    euid: str,
    *,
    tenant_id: str | None = "00000000-0000-0000-0000-000000000001",
    properties: dict | None = None,
):
    return SimpleNamespace(
        euid_spec_version=None,
        uid=uid,
        euid=euid,
        name=f"Object {uid}",
        category="content",
        type="specimen",
        subtype="sample",
        version="1.0",
        bstatus="active",
        tenant_id=tenant_id,
        domain_code="Z",
        issuer_app_code="daylily-tapdb",
        polymorphic_discriminator="generic_instance",
        json_addl={"properties": properties or {}},
        created_dt=datetime(2026, 1, 1, tzinfo=UTC),
        modified_dt=datetime(2026, 1, 2, tzinfo=UTC),
        is_deleted=False,
        parent_of_lineages=_Related(),
        child_of_lineages=_Related(),
    )


def _lineage(uid: int, euid: str, parent, child):
    row = SimpleNamespace(
        euid_spec_version=None,
        uid=uid,
        euid=euid,
        name=euid,
        parent_instance=parent,
        child_instance=child,
        parent_instance_uid=parent.uid,
        child_instance_uid=child.uid,
        relationship_type="contains",
        tenant_id=parent.tenant_id,
        domain_code="Z",
        issuer_app_code="daylily-tapdb",
        json_addl={"properties": {}},
        created_dt=datetime(2026, 1, 1, tzinfo=UTC),
        is_deleted=False,
    )
    parent.parent_of_lineages.rows.append(row)
    child.child_of_lineages.rows.append(row)
    return row


def _config(tmp_path):
    domain_registry = tmp_path / "domain_code_registry.json"
    prefix_registry = tmp_path / "prefix_ownership_registry.json"
    domain_registry.write_text(
        json.dumps({"version": "0.4.0", "domains": {"Z": {"name": "unit-test"}}}),
        encoding="utf-8",
    )
    prefix_registry.write_text(
        json.dumps(
            {
                "version": "0.4.0",
                "ownership": {
                    "Z": {
                        prefix: {"issuer_app_code": "daylily-tapdb"}
                        for prefix in (
                            "ADT",
                            "EDG",
                            "GSE",
                            "GVR",
                            "MSG",
                            "SYS",
                            "TPX",
                            "XRF",
                        )
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    path = tmp_path / "tapdb-config.yaml"
    path.write_text(
        json.dumps(
            {
                "meta": {
                    "config_version": 4,
                    "issuance_profile": {"version": 1, "mode": "canonical"},
                    "client_id": "example",
                    "database_name": "graph",
                    "owner_repo_name": "daylily-tapdb",
                    "domain_registry_path": str(domain_registry),
                    "prefix_ownership_registry_path": str(prefix_registry),
                },
                "target": {
                    "engine_type": "local",
                    "host": "localhost",
                    "port": 5432,
                    "ui_port": 8000,
                    "user": "tapdb_runtime",
                    "password": "",
                    "database": "tapdb",
                    "schema_name": "tapdb_unit",
                    "domain_code": "Z",
                },
                "safety": {
                    "safety_tier": "local",
                    "destructive_operations": "confirm_required",
                },
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def test_mount_is_atomic_explicit_authenticated_and_exact(tmp_path) -> None:
    app = FastAPI()
    limits = DagV2Limits(max_depth=4, max_nodes=100, max_search_page_size=25)

    missing = mount_tapdb_dag_surfaces(
        app,
        config_path=str(tmp_path / "missing.yaml"),
        service_id="example-service",
        display_name="Example Service",
        auth_dependency=lambda _request: {"username": "operator"},
        limits=limits,
    )
    assert missing.mounted is False
    assert missing.reason is DagV2EligibilityReason.MISSING_CONFIG
    assert missing.advertisement is None
    assert not any(route.path == "/api/dag/manifest" for route in app.routes)

    no_auth = mount_tapdb_dag_surfaces(
        app,
        config_path=str(_config(tmp_path)),
        service_id="example-service",
        display_name="Example Service",
        auth_dependency=None,
        limits=limits,
    )
    assert no_auth.reason is DagV2EligibilityReason.AUTH_REQUIRED

    async def authenticated(_request: Request):
        return {"username": "operator"}

    mounted = mount_tapdb_dag_surfaces(
        app,
        config_path=str(_config(tmp_path)),
        service_id="example-service",
        display_name="Example Service",
        auth_dependency=authenticated,
        limits=limits,
    )
    assert mounted.mounted is True
    assert mounted.manifest is not None
    assert mounted.manifest.service_id == "example-service"
    assert mounted.manifest.contract == DAG_V2_CONTRACT
    assert mounted.manifest.features == {
        "typed_external_references": True,
        "typed_external_identifiers": True,
        "external_reference_search": True,
        "typed_graph_presentation": True,
        "snapshot_metadata": True,
        "outbound_fetch": False,
    }
    mismatch = mount_tapdb_dag_surfaces(
        app,
        config_path=str(_config(tmp_path)),
        service_id="example_service",
        display_name="Example Service",
        auth_dependency=authenticated,
        limits=limits,
    )
    assert mismatch.reason is DagV2EligibilityReason.SERVICE_IDENTITY_MISMATCH


def test_manifest_validation_has_no_alias_or_v1_fallback(tmp_path) -> None:
    app = FastAPI()

    async def authenticated(_request: Request):
        return {"username": "operator"}

    result = mount_tapdb_dag_surfaces(
        app,
        config_path=str(_config(tmp_path)),
        service_id="zebra-day",
        display_name="Zebra Day",
        auth_dependency=authenticated,
        limits=DagV2Limits(max_depth=3, max_nodes=50, max_search_page_size=20),
    )
    payload = result.manifest.to_dict()
    assert validate_dag_v2_manifest(payload, expected_service_id="zebra-day") is None
    reason = DagV2EligibilityReason
    for bad, expected in [
        (None, reason.MISSING_MANIFEST),
        (dict(payload, eligible=False), reason.MOUNT_UNAVAILABLE),
        (dict(payload, endpoints=[]), reason.VERSION_MISMATCH),
        (
            dict(payload, endpoints=payload["endpoints"][:1] * 3),
            reason.VERSION_MISMATCH,
        ),
        (dict(payload, limits=None), reason.INVALID_LIMITS),
        (dict(payload, limits={}), reason.INVALID_LIMITS),
        (dict(payload, display_name=None), reason.VERSION_MISMATCH),
        (dict(payload, display_name="not\nexact"), reason.VERSION_MISMATCH),
        (dict(payload, features={}), reason.VERSION_MISMATCH),
        (dict(payload, manifest_revision="changed"), reason.VERSION_MISMATCH),
    ]:
        assert (
            validate_dag_v2_manifest(bad, expected_service_id="zebra-day") is expected
        )
    assert (
        validate_dag_v2_manifest(payload, expected_service_id=" ")
        is reason.SERVICE_IDENTITY_MISMATCH
    )
    assert (
        validate_dag_v2_manifest(payload, expected_service_id="zebra_day")
        is DagV2EligibilityReason.SERVICE_IDENTITY_MISMATCH
    )
    old_contract = dict(payload, extension="tapdb.dag_v1", contract="dag:v1")
    assert (
        validate_dag_v2_manifest(old_contract, expected_service_id="zebra-day")
        is DagV2EligibilityReason.VERSION_MISMATCH
    )


def test_dag_mount_preserves_host_routes_and_rolls_back_partial_inclusion(
    tmp_path, monkeypatch
):
    opts = dict(
        config_path=str(_config(tmp_path)),
        service_id="catalog",
        display_name="Catalog",
        auth_dependency=lambda: {"username": "host"},
        limits=DagV2Limits(3, 25, 10),
    )
    app = FastAPI()
    reason = DagV2EligibilityReason
    for overrides, expected in [
        ({"config_path": ""}, reason.MISSING_CONFIG),
        ({"config_path": "relative.yaml"}, reason.MISSING_CONFIG),
        ({"service_id": "bad service"}, reason.SERVICE_IDENTITY_MISMATCH),
        ({"display_name": " "}, reason.SERVICE_IDENTITY_MISMATCH),
        ({"limits": {}}, reason.INVALID_LIMITS),
    ]:
        assert mount_tapdb_dag_surfaces(app, **(opts | overrides)).reason is expected
    for limits in [(True, 1, 1), (33, 1, 1), (1, 10001, 1), (1, 1, 101)]:
        with pytest.raises(ValueError):
            DagV2Limits(*limits)
    host = FastAPI()
    host.get("/api/dag/manifest")(lambda: {"owner": "host"})
    assert mount_tapdb_dag_surfaces(host, **opts).reason is reason.MOUNT_UNAVAILABLE
    assert TestClient(host).get("/api/dag/manifest").json() == {"owner": "host"}
    previous = app.state.tapdb_dag_v2_advertisement = {"owner": "host"}
    original_routes = list(app.routes)
    include = app.include_router

    def interrupted(router):
        include(router)
        app.state.tapdb_dag_v2_mount = "partial"
        raise RuntimeError("host rejected mount")

    with monkeypatch.context() as patch:
        patch.setattr(app, "include_router", interrupted)
        assert mount_tapdb_dag_surfaces(app, **opts).reason is reason.MOUNT_UNAVAILABLE
    assert app.routes == original_routes and not hasattr(
        app.state, "tapdb_dag_v2_mount"
    )
    assert app.state.tapdb_dag_v2_advertisement is previous
    mounted = mount_tapdb_dag_surfaces(app, **opts)
    assert mounted.mounted and mount_tapdb_dag_surfaces(app, **opts) is mounted


def test_graph_v2_refuses_invalid_layout_fields_and_scope():
    from daylily_tapdb.services.graph_payloads import build_visible_graph_v2_payload

    root = _instance(1, "root")
    child = _instance(2, "child")
    other = _instance(3, "neighbor")
    link = _lineage(1, "first", root, child)
    second = _lineage(2, "second", root, other)

    def render(**kwargs):
        opts = dict(service_id="catalog", record_type="instance", depth=1, max_nodes=4)
        return build_graph_v2_payload(root, **(opts | kwargs))

    fanout = dict(relationship_types=["contains"], max_degree=2, reason="layout")
    for bad in (
        "json",
        {"role": " padded"},
        {"extra": True},
        {"expected_fanout": []},
        {"expected_fanout": dict(fanout, relationship_types=[])},
        {"expected_fanout": dict(fanout, max_degree=True)},
        {"expected_fanout": dict(fanout, reason="")},
    ):
        root.json_addl = {"properties": {"graph_presentation": bad}}
        result = render()
        assert result["meta"]["node_errors"] == 1
        assert "invalid_node_presentation" in json.dumps(result)
    root.json_addl = {"properties": []}
    assert render()["meta"]["node_errors"] == 1
    root.json_addl = {"properties": {"auth_token": "private", "service_url": "local"}}
    assert "private" not in json.dumps(render())
    assert "max_edges" in render(max_edges=1)["meta"]["truncation_reason"]
    for invalid in (
        dict(depth=False),
        dict(max_nodes=0),
        dict(max_edges=-1),
        dict(snapshot_at=datetime(2026, 1, 1)),
    ):
        with pytest.raises(ValueError):
            render(**invalid)
    link.issuer_app_code = "elsewhere"
    with pytest.raises(DagV2GraphContractError, match="scope"):
        render()
    link.issuer_app_code = root.issuer_app_code
    child.issuer_app_code = "elsewhere"
    with pytest.raises(DagV2GraphContractError, match="cross-owner"):
        render()
    child.issuer_app_code = root.issuer_app_code

    def visible(rows, **settings):
        opts = dict(service_id="catalog", max_nodes=10, max_edges=1)
        return build_visible_graph_v2_payload(rows, [second, link], **(opts | settings))

    for invalid in (
        dict(max_nodes=True),
        dict(max_edges=0),
        dict(snapshot_at=datetime(2026, 1, 1)),
    ):
        with pytest.raises(ValueError):
            visible([root], **invalid)
    with pytest.raises(DagV2GraphContractError, match="duplicate"):
        visible([root, root])
    with pytest.raises(DagV2GraphContractError, match="missing"):
        visible([_instance(4, "")])
    assert len(visible([root, other])["elements"]["edges"]) == 1
    assert "max_edges" in visible([root, child, other])["meta"]["truncation_reason"]
    link.child_instance = None
    incomplete = visible([root, child, other])
    assert (
        incomplete["elements"]["edges"] == []
        and incomplete["meta"]["blocked_relationships"] == 1
    )
    assert "unavailable_endpoint" in json.dumps(incomplete)
    assert "unavailable_endpoint" in json.dumps(render())
    link.child_instance = child
    link.euid = ""
    assert "invalid_relationship" in json.dumps(render())
    assert "invalid_relationship" in json.dumps(visible([root, child]))
    with pytest.raises(DagV2GraphContractError, match="domain/owner"):
        root.domain_code = ""
        render()


def test_graph_v2_snapshot_presentation_and_truncation() -> None:
    root = _instance(
        1,
        "persisted-root",
        properties={
            "graph_presentation": {
                "role": "source",
                "collapse_by_default": False,
                "expected_fanout": {
                    "relationship_types": ["contains"],
                    "max_degree": 4,
                    "reason": "bounded source fanout",
                },
            }
        },
    )
    child = _instance(2, "persisted-child")
    _lineage(3, "persisted-edge", root, child)

    payload = build_graph_v2_payload(
        root,
        record_type="instance",
        service_id="example-service",
        depth=0,
        max_nodes=10,
        snapshot_at=datetime(2026, 1, 3, tzinfo=UTC),
    )
    assert payload["meta"]["contract"] == "dag:v2"
    assert payload["meta"]["snapshot_at"] == "2026-01-03T00:00:00+00:00"
    assert len(payload["meta"]["graph_revision"]) == 64
    assert payload["meta"]["truncated"] is True
    assert payload["meta"]["truncation_reason"] == "max_depth"
    node = payload["elements"]["nodes"][0]["data"]
    assert node["presentation"]["role"] == "source"
    assert node["external_refs"] == []
    assert node["external_identifiers"] == []


def test_graph_v2_rejects_self_loop_cycle_cross_tenant_and_metadata_edges() -> None:
    root = _instance(1, "persisted-root")
    self_loop = _lineage(2, "persisted-self-loop", root, root)
    self_loop_result = build_graph_v2_payload(
        root,
        record_type="instance",
        service_id="example-service",
        depth=2,
        max_nodes=10,
    )
    assert self_loop_result["elements"]["edges"] == []
    assert self_loop_result["meta"]["blocked_relationships"] == 1
    root.parent_of_lineages.rows.remove(self_loop)
    root.child_of_lineages.rows.remove(self_loop)

    other = _instance(
        3,
        "persisted-other-tenant",
        tenant_id="00000000-0000-0000-0000-000000000002",
    )
    _lineage(4, "persisted-cross-tenant", root, other)
    with pytest.raises(DagV2GraphContractError, match="Cross-tenant"):
        build_graph_v2_payload(
            root,
            record_type="instance",
            service_id="example-service",
            depth=2,
            max_nodes=10,
        )

    isolated = _instance(
        5,
        "persisted-metadata-source",
        properties={"external_payload": {"tapdb_graph": {"copied": True}}},
    )
    isolated_result = build_graph_v2_payload(
        isolated,
        record_type="instance",
        service_id="example-service",
        depth=0,
        max_nodes=10,
    )
    assert isolated_result["meta"]["node_errors"] == 1
    assert isolated_result["elements"]["nodes"][0]["data"]["external_refs"] == []


class _ObjectQuery:
    def __init__(self, rows):
        self.rows = list(rows)

    def filter_by(self, **values):
        return _ObjectQuery(
            row
            for row in self.rows
            if all(getattr(row, key, None) == value for key, value in values.items())
        )

    def options(self, *args):
        return self

    def yield_per(self, size):
        return iter(self.all())

    def filter(self, *args):
        return self

    def order_by(self, *args):
        return self

    def limit(self, value):
        return _ObjectQuery(self.rows[:value])

    def all(self):
        return list(self.rows)

    def one_or_none(self):
        assert len(self.rows) <= 1
        return self.first()

    def first(self):
        return self.rows[0] if self.rows else None


class _ObjectSession:
    def __init__(self, root):
        self.root = root

    def query(self, model, *columns):
        if columns:
            model = model.class_
        return _ObjectQuery([self.root] if model is generic_instance else [])


class _Connection:
    def __init__(self, root):
        self.session = _ObjectSession(root)
        self.app_username = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    @contextmanager
    def session_scope(self, *, isolation_level=None, read_only=False):
        yield self.session


def _single_instance_client(monkeypatch, tmp_path, root):
    def parse_bound_label(value, *, spec_version):
        assert value == root.euid and spec_version == "1.0.1"
        return SimpleNamespace(canonical=value)

    monkeypatch.setattr(
        "daylily_tapdb.services.object_lookup.parse_euid", parse_bound_label
    )
    app = FastAPI()

    async def authenticated(request: Request):
        if request.headers.get("authorization") != "Bearer test-token":
            raise HTTPException(status_code=401, detail="auth_required")
        return {"username": "operator"}

    monkeypatch.setattr(
        "daylily_tapdb.web.runtime.get_db", lambda _path: _Connection(root)
    )
    # Test the HTTP dispatch boundary. The native reader runs against
    # PostgreSQL in test_graph_and_search_reuse_only_the_scoped_projection.
    monkeypatch.setattr(
        "daylily_tapdb.web.dag_v2.GraphLineageReader",
        lambda session: SimpleNamespace(
            prefetch=lambda *_: None,
            neighbors=lambda _: (),
            materialize=lambda *_: None,
            outgoing={root.uid: []},
        ),
    )
    result = mount_tapdb_dag_surfaces(
        app,
        config_path=str(_config(tmp_path)),
        service_id="example-service",
        display_name="Example Service",
        auth_dependency=authenticated,
        limits=DagV2Limits(max_depth=2, max_nodes=20, max_search_page_size=5),
    )
    assert result.mounted is True
    return TestClient(app)


@pytest.mark.parametrize(
    ("metadata", "error"),
    [
        ({}, None),
        ({"private_note": "local-only", "graph_presentation": "local-only"}, None),
        ({"properties": None}, "invalid_node_contract"),
        ({"properties": []}, "invalid_node_contract"),
        ({"properties": False}, "invalid_node_contract"),
        ({"properties": "local-only"}, "invalid_node_contract"),
        ({"object_euid": "local-only"}, "invalid_external_reference"),
    ],
)
def test_search_links_resolve_the_same_flat_record_in_detail_and_graph(
    monkeypatch, tmp_path, metadata, error
):
    root = _instance(1, "persisted-root")
    root.json_addl = metadata
    client = _single_instance_client(monkeypatch, tmp_path, root)
    headers = {"authorization": "Bearer test-token"}
    page = client.get("/api/dag/v2/search?record_type=instance", headers=headers)
    assert page.status_code == 200
    (hit,) = page.json()["items"]
    detail = client.get(hit["href"], headers=headers)
    graph = client.get(hit["graph_href"], headers=headers)
    assert detail.status_code == graph.status_code == 200
    node = detail.json()
    result = graph.json()
    assert result["elements"] == {"nodes": [{"data": node}], "edges": []}
    for key in ("euid", "euid_spec_version", "record_type", "service_id", "tenant_id"):
        assert node[key] == hit[key]
    assert node["properties"] == node["presentation"] == {}
    assert node["external_refs"] == node["external_identifiers"] == []
    assert "local-only" not in page.text + detail.text + graph.text
    if error is None:
        assert node["display_label"] == hit["display_label"] == root.name
        assert "traversal_boundary" not in node
        assert result["meta"]["partial"] is False
        assert result["warnings"] == []
    else:
        assert node["traversal_boundary"]["code"] == error
        assert node["expandable"] is False
        assert result["meta"]["node_errors"] == 1


def test_flat_nodes_keep_persisted_lineage_and_its_scope_rules():
    root = _instance(1, "persisted-root")
    child = _instance(2, "persisted-child")
    root.json_addl = {"note": "flat source"}
    child.json_addl = {}
    edge = _lineage(3, "persisted-edge", root, child)
    options = dict(record_type="instance", service_id="catalog", depth=1, max_nodes=2)
    graph = build_graph_v2_payload(root, **options)
    assert graph["meta"]["partial"] is False
    assert {n["data"]["euid"] for n in graph["elements"]["nodes"]} == {
        root.euid,
        child.euid,
    }
    assert [e["data"]["id"] for e in graph["elements"]["edges"]] == [edge.euid]
    child.tenant_id = None
    with pytest.raises(DagV2GraphContractError, match="Cross-tenant"):
        build_graph_v2_payload(root, **options)

    edge.json_addl = {}
    detail = build_object_detail_v2_payload(
        edge, record_type="lineage", service_id="catalog"
    )
    assert detail["traversal_boundary"]["code"] == "invalid_node_contract"


def test_ordinary_flat_template_exposes_no_public_metadata():
    template = SimpleNamespace(
        euid="persisted-template",
        euid_spec_version=None,
        name="Ordinary template",
        category="content",
        type="specimen",
        subtype="sample",
        version="1.0",
        json_addl={"description": "local-only"},
    )
    options = dict(record_type="template", service_id="catalog")
    detail = build_object_detail_v2_payload(template, **options)
    assert "traversal_boundary" not in detail
    assert detail["properties"] == {}
    graph = build_graph_v2_payload(template, **options, depth=0, max_nodes=1)
    assert graph["elements"] == {"nodes": [{"data": detail}], "edges": []}
    assert "local-only" not in json.dumps(graph)


@pytest.mark.parametrize(
    ("subtype", "version"),
    [("tapdb_object", "2.0"), ("tapdb_object", "3.0"), ("opaque", "1.0")],
)
def test_xrf_template_declarations_are_not_target_instances(subtype, version):
    template = SimpleNamespace(
        euid="persisted-template",
        euid_spec_version=None,
        **_canonical_template_definition(subtype, version),
    )
    options = dict(record_type="template", service_id="catalog")
    detail = build_object_detail_v2_payload(template, **options)
    assert "traversal_boundary" not in detail
    assert detail["external_refs"] == detail["external_identifiers"] == []
    if subtype == "tapdb_object":
        assert detail["properties"]["target_object_euid"] is None

    template.json_addl = {**template.json_addl, "target_object_euid": "local-only"}
    bad = build_object_detail_v2_payload(template, **options)
    assert bad["traversal_boundary"]["code"] == "invalid_external_reference"


@pytest.mark.parametrize(
    "pseudo_edge",
    [
        {"object_euid": None},
        {"target_object_euid": "local-only"},
        {"copied_object_euid": "local-only"},
        {"external_payload": {"tapdb_graph": {}}},
    ],
)
@pytest.mark.parametrize("layer", ["flat", "mixed", "nested"])
def test_pseudo_edges_stop_projection_at_both_metadata_layers(pseudo_edge, layer):
    root = _instance(1, "persisted-root")
    _lineage(3, "persisted-edge", root, _instance(2, "persisted-child"))
    root.json_addl = {
        "flat": pseudo_edge,
        "mixed": {**pseudo_edge, "properties": {"name": "local-only"}},
        "nested": {"properties": pseudo_edge},
    }[layer]
    options = dict(record_type="instance", service_id="catalog")
    node = build_object_detail_v2_payload(root, **options)
    assert node["traversal_boundary"]["code"] == "invalid_external_reference"
    graph = build_graph_v2_payload(root, **options, depth=1, max_nodes=2)
    assert graph["elements"] == {"nodes": [{"data": node}], "edges": []}
    assert "local-only" not in json.dumps(graph)


def test_v2_routes_are_authenticated_and_dispatch_exact_external_search(
    monkeypatch, tmp_path
) -> None:
    root = _instance(1, "persisted-root")
    client = _single_instance_client(monkeypatch, tmp_path, root)
    generic_calls = []
    external_calls = []

    def fake_search(_session, **kwargs):
        generic_calls.append(kwargs)
        return {
            "items": [
                {
                    "euid": root.euid,
                    "euid_spec_version": "1.0.1",
                    "record_type": "instance",
                    "system": "private",
                    "href": "wrong",
                }
            ],
            "page": {"limit": kwargs["limit"], "returned": 0, "next_cursor": None},
            "filters": {},
        }

    def fake_external_search(_session, **kwargs):
        external_calls.append(kwargs)
        if not kwargs["external_object_euid"]:
            raise ValueError(
                "external_service_id and external_object_euid are required together"
            )
        return {
            "items": [],
            "page": {"limit": kwargs["limit"], "returned": 0, "next_cursor": None},
            "filters": {},
        }

    monkeypatch.setattr("daylily_tapdb.web.dag_v2.search_objects", fake_search)
    monkeypatch.setattr(
        "daylily_tapdb.web.dag_v2.search_external_reference_sources",
        fake_external_search,
    )
    headers = {"authorization": "Bearer test-token"}

    assert client.get("/api/dag/manifest").status_code == 401
    assert client.get("/api/dag/manifest", headers=headers).status_code == 200
    detail = client.get("/api/dag/v2/object/persisted-root", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["service_id"] == "example-service"
    graph = client.get(
        "/api/dag/v2/data?start_euid=persisted-root&depth=0", headers=headers
    )
    assert graph.status_code == 200
    for option in ("depth=3", "max_nodes=21"):
        assert (
            client.get(
                f"/api/dag/v2/data?start_euid=persisted-root&{option}", headers=headers
            ).status_code
            == 422
        )
    with monkeypatch.context() as patch:
        patch.setattr(
            "daylily_tapdb.web.dag_v2.find_object_by_euid", lambda *_: (None, None)
        )
        assert (
            client.get(
                "/api/dag/v2/data?start_euid=persisted-root", headers=headers
            ).status_code
            == 404
        )
        assert (
            client.get("/api/dag/v2/object/persisted-root", headers=headers).status_code
            == 404
        )

    generic = client.get("/api/dag/v2/search?record_type=instance", headers=headers)
    assert generic.status_code == 200, generic.text
    assert generic_calls[-1]["record_type"] == "instance"
    item = generic.json()["items"][0]
    assert item["href"] == f"/api/dag/v2/object/{root.euid}" and "system" not in item
    assert item["euid_spec_version"] == "1.0.1"
    assert client.get("/api/dag/v2/search?limit=6", headers=headers).status_code == 422

    non_instance = client.get(
        "/api/dag/v2/search?external_service_id=remote&record_type=all",
        headers=headers,
    )
    assert non_instance.status_code == 422
    incomplete = client.get(
        "/api/dag/v2/search?external_service_id=remote&record_type=instance",
        headers=headers,
    )
    assert incomplete.status_code == 422
    exact = client.get(
        "/api/dag/v2/search?external_service_id=remote&"
        "external_object_euid=persisted-by-owner&external_euid_spec_version=1.0.1&record_type=instance",
        headers=headers,
    )
    assert exact.status_code == 200
    assert external_calls[-1]["external_service_id"] == "remote"
    assert external_calls[-1]["external_object_euid"] == "persisted-by-owner"


@pytest.mark.parametrize("version", ["1.0", "0.9"])
@pytest.mark.parametrize("service", ["ursa", "dewey", "bloom"])
def test_unsupported_reference_is_a_leaf_and_valid_branches_continue(version, service):
    root = _instance(1, "root-label")
    valid = _instance(2, "valid-label")
    descendant = _instance(3, "descendant-label")
    old = _instance(
        4,
        "old-reference-label",
        properties={
            "target_object_euid": "foreign-label",
            "auth": "must-not-be-projected",
            "graph_presentation": "unsupported-old-presentation",
        },
    )
    old.category, old.type, old.subtype, old.version = (
        "reference",
        "external_identifier",
        "tapdb_object",
        version,
    )
    other_parent = _instance(5, "unreachable-parent-label")
    other_child = _instance(6, "unreachable-child-label")
    _lineage(11, "root-valid-edge", root, valid)
    _lineage(12, "valid-descendant-edge", valid, descendant)
    _lineage(13, "root-old-edge", root, old)
    _lineage(14, "other-parent-edge", other_parent, old)
    _lineage(15, "old-child-edge", old, other_child)
    payload = build_graph_v2_payload(
        root, record_type="instance", service_id=service, depth=4, max_nodes=20
    )
    nodes = {n["data"]["euid"]: n["data"] for n in payload["elements"]["nodes"]}
    assert set(nodes) == {root.euid, valid.euid, descendant.euid, old.euid}
    assert len(payload["elements"]["edges"]) == 3
    boundary = nodes[old.euid]
    assert boundary["traversal_boundary"]["status"] == "not_traversed"
    assert boundary["traversal_boundary"]["reference_version"] == version
    assert boundary["properties"] == {}
    assert boundary["external_refs"] == boundary["external_identifiers"] == []
    assert boundary["expandable"] is False
    assert payload["meta"]["partial"] is True
    assert payload["meta"]["truncated"] is False
    assert payload["warnings"][0]["euid"] == old.euid
    assert old.json_addl["properties"]["target_object_euid"] == "foreign-label"
    detail = build_object_detail_v2_payload(
        old, record_type="instance", service_id=service
    )
    assert detail == boundary


def test_unsupported_reference_root_does_not_read_adjacency():
    old = _instance(
        1, "old-root-label", properties={"target_object_euid": "remote-label"}
    )
    old.category, old.type, old.subtype = (
        "reference",
        "external_identifier",
        "tapdb_object",
    )

    class NoAdjacency:
        outgoing = {}

        def prefetch(self, _current, _queue):
            pytest.fail("Unsupported reference adjacency must not be traversed")

        def materialize(self, nodes, edges):
            assert nodes == [old] and edges == []

    result = build_graph_v2_payload(
        old,
        record_type="instance",
        service_id="ursa",
        depth=4,
        max_nodes=20,
        lineage_reader=NoAdjacency(),
    )
    assert len(result["elements"]["nodes"]) == 1
    assert result["elements"]["edges"] == []


def test_boundary_handling_rejects_pseudo_edges_without_bypassing_scope():
    root = _instance(1, "root-label", properties={"target_object_euid": "remote-label"})
    result = build_graph_v2_payload(
        root, record_type="instance", service_id="ursa", depth=4, max_nodes=20
    )
    assert result["meta"]["node_errors"] == 1
    assert result["elements"]["edges"] == []
    root.json_addl = {"properties": {}}
    old = _instance(2, "wrong-owner-reference")
    old.category, old.type, old.subtype = (
        "reference",
        "external_identifier",
        "tapdb_object",
    )
    old.issuer_app_code = "another-owner"
    _lineage(3, "wrong-owner-edge", root, old)
    with pytest.raises(DagV2GraphContractError):
        build_graph_v2_payload(
            root, record_type="instance", service_id="ursa", depth=4, max_nodes=20
        )


def test_visible_graph_preserves_old_reference_but_omits_its_outgoing_assertion():
    from daylily_tapdb.services.graph_payloads import build_visible_graph_v2_payload

    root, old, valid = (
        _instance(i, label)
        for i, label in enumerate(("root-label", "old-label", "valid-label"), 1)
    )
    old.category, old.type, old.subtype = (
        "reference",
        "external_identifier",
        "tapdb_object",
    )
    incoming = _lineage(4, "incoming-label", root, old)
    outgoing = _lineage(5, "outgoing-label", old, valid)
    result = build_visible_graph_v2_payload(
        [root, old, valid],
        [incoming, outgoing],
        service_id="dewey",
        max_nodes=20,
        max_edges=20,
    )
    assert len(result["elements"]["nodes"]) == 3
    assert [e["data"]["euid"] for e in result["elements"]["edges"]] == [incoming.euid]
    assert result["meta"]["unsupported_external_references"] == 1


@pytest.mark.parametrize(
    "properties",
    [
        {"graph_presentation": {"collapse_by_default": "secret-invalid-value"}},
        {"target_object_euid": "private-invalid-target"},
    ],
)
def test_bad_node_is_visible_but_cannot_contribute_descendants(properties):
    root, good, bad, unreachable = (
        _instance(i, label)
        for i, label in enumerate(
            ("root-label", "valid-child-label", "bad-child-label", "unreachable-label"),
            1,
        )
    )
    bad.json_addl = {"properties": properties}
    _lineage(10, "good-edge-label", root, good)
    _lineage(11, "bad-edge-label", root, bad)
    _lineage(12, "unreachable-edge-label", bad, unreachable)
    result = build_graph_v2_payload(
        root, record_type="instance", service_id="dewey", depth=4, max_nodes=20
    )
    nodes = {n["data"]["euid"]: n["data"] for n in result["elements"]["nodes"]}
    assert set(nodes) == {root.euid, good.euid, bad.euid}
    assert nodes[bad.euid]["expandable"] is False
    assert nodes[bad.euid]["properties"] == {}
    assert len(result["elements"]["edges"]) == 2
    assert result["meta"]["node_errors"] == 1
    assert "private-invalid-target" not in json.dumps(result)
    assert "secret-invalid-value" not in json.dumps(result)


def test_invalid_canonical_reference_does_not_stop_its_parent_other_children():
    root, valid, bad = (
        _instance(i, label)
        for i, label in enumerate(
            ("root-label", "valid-child-label", "bad-reference-label"), 1
        )
    )
    bad.category, bad.type, bad.subtype, bad.version = (
        "reference",
        "external_identifier",
        "tapdb_object",
        "2.0",
    )
    bad.json_addl = {"properties": {"target_object_euid": "private-invalid-target"}}
    _lineage(10, "valid-edge-label", root, valid)
    _lineage(11, "bad-edge-label", root, bad)
    result = build_graph_v2_payload(
        root, record_type="instance", service_id="ursa", depth=4, max_nodes=20
    )
    nodes = {n["data"]["euid"]: n["data"] for n in result["elements"]["nodes"]}
    assert set(nodes) == {root.euid, valid.euid, bad.euid}
    assert "traversal_boundary" not in nodes[root.euid]
    assert nodes[bad.euid]["traversal_boundary"]["code"] == "invalid_external_reference"
    assert nodes[root.euid]["external_refs"] == []
    assert "private-invalid-target" not in json.dumps(result)


def test_bad_relationship_and_cycle_preserve_valid_branches():
    root, good, bad = (
        _instance(i, label)
        for i, label in enumerate(
            ("root-label", "valid-child-label", "bad-child-label"), 1
        )
    )
    _lineage(10, "forward-edge-label", root, good)
    _lineage(11, "return-edge-label", good, root)
    malformed = _lineage(12, "malformed-edge-label", root, bad)
    malformed.json_addl = {
        "properties": {"assertion_provenance": " invalid-private-value "}
    }
    result = build_graph_v2_payload(
        root, record_type="instance", service_id="ursa", depth=4, max_nodes=20
    )
    assert {n["data"]["euid"] for n in result["elements"]["nodes"]} == {
        root.euid,
        good.euid,
    }
    assert len(result["elements"]["edges"]) == 1
    assert result["meta"]["blocked_relationships"] == 2
    assert "invalid-private-value" not in json.dumps(result)


def test_missing_endpoint_is_reported_without_leaking_the_hidden_identity():
    root, hidden, good = (
        _instance(i, label)
        for i, label in enumerate(
            ("root-label", "private-hidden-label", "valid-child-label"), 1
        )
    )
    missing = _lineage(10, "missing-edge-label", root, hidden)
    missing.child_instance = None
    _lineage(11, "valid-edge-label", root, good)
    result = build_graph_v2_payload(
        root, record_type="instance", service_id="ursa", depth=4, max_nodes=20
    )
    assert len(result["elements"]["nodes"]) == 2
    assert result["meta"]["blocked_relationships"] == 1
    assert "private-hidden-label" not in json.dumps(result)
