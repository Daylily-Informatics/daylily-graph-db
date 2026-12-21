"""Feature-parity gate for the sole TapDB web implementation."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from daylily_auth_cognito.admin.client import CognitoAdminClient
from daylily_auth_cognito.errors import AccessDenied, InvalidCredentials, Unavailable
from daylily_auth_cognito.runtime import (
    CognitoVerifier,
    VerifiedAccess,
    VerifiedIdentity,
    VerifiedLogin,
)
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

import daylily_tapdb.gui.auth_routes as auth_routes
import daylily_tapdb.gui.router as gui_router
from daylily_tapdb.audit import AuditEntry
from daylily_tapdb.gui.auth_routes import create_tapdb_gui_auth_router
from daylily_tapdb.gui.router import _build_templates, create_tapdb_gui_router
from daylily_tapdb.schema_inventory import TapdbSchemaInventory
from daylily_tapdb.web import management
from daylily_tapdb.web.dag_v2 import DagV2Limits, _build_router, _manifest_for

ROOT = Path(__file__).resolve().parents[1]


def _routes(router):
    return {
        (method, route.path)
        for route in router.routes
        for method in getattr(route, "methods", set()) - {"HEAD", "OPTIONS"}
    }


def test_canonical_gui_covers_every_still_valid_admin_capability():
    gui = create_tapdb_gui_router(config_path="/tmp/explicit-config.yaml")
    auth = create_tapdb_gui_auth_router(templates=_build_templates(None))
    dag = _build_router(
        config_path="/tmp/explicit-config.yaml",
        manifest=_manifest_for(
            service_id="tapdb",
            display_name="TapDB",
            limits=DagV2Limits(max_depth=8, max_nodes=1_000, max_search_page_size=100),
        ),
        auth_dependency=lambda _request: {"username": "operator"},
    )
    mounted = _routes(gui) | _routes(auth) | _routes(dag)
    capabilities = {
        "authentication": {
            ("GET", "/login"),
            ("POST", "/login"),
            ("GET", "/auth/login"),
            ("GET", "/auth/callback"),
            ("GET", "/signup"),
            ("POST", "/signup"),
            ("GET", "/logout"),
            ("GET", "/change-password"),
            ("POST", "/change-password"),
        },
        "overview_search_and_audit": {
            ("GET", "/"),
            ("GET", "/search"),
            ("GET", "/api/search"),
            ("GET", "/graph"),
            ("GET", "/api/graph"),
            ("GET", "/audit"),
            ("GET", "/api/audit"),
        },
        "templates": {
            ("GET", "/templates"),
            ("GET", "/templates/new"),
            ("POST", "/api/templates"),
            ("POST", "/api/templates/validate"),
            ("POST", "/api/templates/repository/import"),
            ("GET", "/api/templates/repository/download"),
        },
        "objects_lineage_and_repair": {
            ("GET", "/object/{euid}"),
            ("POST", "/api/create/{template_euid}"),
            ("PATCH", "/api/objects/{euid}"),
            ("DELETE", "/api/objects/{euid}"),
            ("POST", "/api/object/{euid}/lineage"),
            ("POST", "/api/object/{euid}/repairs"),
            ("POST", "/api/object/{euid}/revalidate"),
        },
        "operations": {
            ("GET", "/admin/readiness"),
            ("GET", "/admin/inventory"),
            ("GET", "/admin/meridian"),
            ("GET", "/admin/metrics"),
            ("GET", "/admin/runtime"),
            ("GET", "/admin/backups"),
            ("GET", "/api/admin/backups/health"),
            ("GET", "/api/admin/backups/plan"),
            ("POST", "/api/admin/backups"),
            ("POST", "/api/admin/backups/{ref}/verify"),
            ("POST", "/api/admin/backups/{ref}/restore/stage"),
            ("POST", "/api/admin/backups/{ref}/restore/apply"),
            ("POST", "/api/admin/backups/{ref}/rehearse"),
        },
        "dag_v2": {
            ("GET", "/api/dag/manifest"),
            ("GET", "/api/dag/v2/object/{euid}"),
            ("GET", "/api/dag/v2/data"),
            ("GET", "/api/dag/v2/search"),
        },
    }
    for name, expected in capabilities.items():
        assert expected <= mounted, f"canonical GUI lost {name}: {expected - mounted}"

    removed = {
        ("POST", "/templates/save"),
        ("POST", "/templates/repository/export"),
        ("GET", "/api/graph/manifest"),
        ("GET", "/api/graph/data"),
        ("GET", "/api/external-graph"),
        ("GET", "/external-link/{euid}"),
        ("POST", "/external-link/{euid}"),
        ("POST", "/api/external-link/{euid}"),
        ("GET", "/api/backups"),
        ("POST", "/api/backups"),
    }
    assert removed.isdisjoint(mounted)


def test_canonical_graph_ui_retains_valid_admin_features_without_v1_proxying():
    template = (ROOT / "daylily_tapdb/gui/templates/graph.html").read_text()
    script = (ROOT / "daylily_tapdb/gui/static/js/tapdb-graph.js").read_text()
    combined = template + script

    for retained_feature in (
        'id="start-euid"',
        'id="depth"',
        'id="max-nodes"',
        'id="max-edges"',
        'id="search-query"',
        'id="find-euid"',
        'id="transparency-slider"',
        'id="distance-slider"',
        'id="type-checkboxes"',
        'id="subtype-buttons"',
        'value="dagre"',
        'value="cose"',
        'value="breadthfirst"',
        'value="circle"',
        'value="grid"',
        "runWaveFromNode",
        "runNeighborhoodFromNode",
        "createLineageEdge",
        "deleteGraphObject",
        'id="graph-save"',
        'id="graph-mermaid-source"',
        'id="node-info-content"',
        'id="tapdb-graph-payload"',
        "renderExternalRefs",
        "renderExternalIdentifiers",
    ):
        assert retained_feature in combined

    assert "window.TAPDB_GRAPH_CAN_MUTATE" in template
    assert "/api/graph" in script
    assert "/api/dag/v2/object/" in script
    assert "/api/object/${encodeURIComponent(childId)}/lineage" in script
    assert "/api/objects/${encodeURIComponent(objectId)}?apply=true" in script
    assert "window.confirm" in script
    assert "expected_revision=${expected}" in script
    assert "expected_revision: displayedRevision(child)" in script
    assert "related_expected_revision: displayedRevision(parent)" in script
    assert "record_revision: payload.record_revision" in script
    assert "response.status === 409" in script
    assert "graph | tojson" not in template

    assert not (ROOT / "admin/main.py").exists()
    assert not (ROOT / "daylily_tapdb/web/dag.py").exists()

    for removed_capability in (
        "TAPDB_GRAPH_BOOTSTRAP",
        "mergeExternalRef",
        "buildExternalGraphUrl",
        "fetchExternalObjectData",
        "/api/dag/data",
        "/api/dag/object/",
        "/api/dag/external",
        "graph_expandable",
        "root_euid",
        "is_external_bridge",
    ):
        assert removed_capability not in combined


class _GuiResult:
    def __init__(self, *, scalar=None, rows=()):
        self.scalar_value = scalar
        self.rows = list(rows)

    def scalar(self):
        return self.scalar_value

    def mappings(self):
        return self

    def __iter__(self):
        return iter(self.rows)


class _GuiSession:
    def __init__(self, *, active_schema="tapdb_app"):
        self.active_schema = active_schema

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def query(self, _model):
        return _GuiQuery()

    def execute(self, statement, _params=None):
        sql = str(statement)
        if "current_database" in sql:
            return _GuiResult(scalar="tapdb_database")
        if "current_schema" in sql:
            return _GuiResult(scalar=self.active_schema)
        if "current_schemas" in sql:
            return _GuiResult(scalar=[self.active_schema, "public"])
        if "FROM pg_namespace" in sql:
            return _GuiResult(
                rows=[{"schema_name": "public"}, {"schema_name": self.active_schema}]
            )
        if "FROM pg_views" in sql:
            return _GuiResult(rows=[{"view_name": "active_objects"}])
        if "FROM pg_matviews" in sql:
            return _GuiResult(rows=[{"view_name": "object_rollup"}])
        raise AssertionError(f"Unexpected inventory query: {sql}")


class _GuiQuery:
    def filter_by(self, **_kwargs):
        return self

    def filter(self, *_args):
        return self

    def order_by(self, *_args):
        return self

    def limit(self, _value):
        return self

    def all(self):
        return []


class _GuiConnection:
    def __init__(self, session):
        self.session = session
        self.app_username = None
        self._bundle = SimpleNamespace(cfg={"client_id": "gui-tests"})

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def session_scope(self, **_kwargs):
        return self.session


@pytest.fixture
def canonical_gui_client():
    app = FastAPI()
    app.include_router(create_tapdb_gui_router(config_path="/tmp/explicit-config.yaml"))

    async def admin_user(request: Request):
        user = {
            "username": "operator@example.test",
            "actor_issuer": "host",
            "actor_subject": "operator",
            "email": "operator@example.test",
            "role": "admin",
        }
        request.state.user = user
        return user

    app.dependency_overrides[gui_router.require_tapdb_gui_user] = admin_user
    app.dependency_overrides[gui_router.require_tapdb_gui_admin] = admin_user
    return TestClient(app, base_url="https://localhost")


def test_canonical_gui_operator_inventory_retains_admin_database_inspection(
    monkeypatch,
):
    live = TapdbSchemaInventory(schema_name="tapdb_app")
    live.add_column("generic_instance", "euid")
    live.add_sequence("euid_seq")
    live.add_function("set_euid()")
    live.add_trigger("generic_instance", "set_instance_euid")
    live.add_index("generic_instance", "generic_instance_euid_key")
    connection = _GuiConnection(_GuiSession())
    monkeypatch.setattr(management, "get_db", lambda _path: connection)
    monkeypatch.setattr(
        "daylily_tapdb.schema_inventory.load_live_schema_inventory",
        lambda _session, *, schema_name: live,
    )

    payload = management._inventory_payload(
        config_path="/tmp/explicit-config.yaml", username="operator@example.test"
    )

    assert connection.app_username == "operator@example.test"
    assert payload["database_name"] == "tapdb_database"
    assert payload["active_schema"] == "tapdb_app"
    assert payload["tables"] == ["generic_instance"]
    assert payload["columns"] == {"generic_instance": ["euid"]}
    assert payload["views"] == ["active_objects"]
    assert payload["materialized_views"] == ["object_rollup"]
    assert payload["sequences"] == ["euid_seq"]
    assert payload["functions"] == ["set_euid()"]
    assert payload["triggers"] == [
        {"table": "generic_instance", "name": "set_instance_euid"}
    ]
    assert payload["indexes"] == [
        {"table": "generic_instance", "name": "generic_instance_euid_key"}
    ]

    monkeypatch.setattr(
        management,
        "get_db",
        lambda _path: _GuiConnection(_GuiSession(active_schema="")),
    )
    with pytest.raises(RuntimeError, match="schema is not configured"):
        management._inventory_payload(
            config_path="/tmp/explicit-config.yaml", username="operator@example.test"
        )


def test_canonical_gui_audit_browser_preserves_role_scoping_and_filters(monkeypatch):
    connection = _GuiConnection(_GuiSession())
    monkeypatch.setattr(management, "get_db", lambda _path: connection)
    captured = []
    entry = AuditEntry(
        audit_uid=21,
        audit_euid="audit-row",
        record_table="generic_instance",
        record_uid=1,
        domain_code="Z",
        issuer_app_code="gui-tests",
        current_context={"name": "Persisted object"},
        evidence_format=None,
        revision=2,
        attribution={"actor_issuer": "host", "actor_subject": "subject"},
        before_state=None,
        after_state={"name": "Persisted object"},
        euid="<persisted-object-euid>",
        changed_by="person@example.test",
        operation_type="UPDATE",
        changed_at=datetime(2026, 9, 4, 6, tzinfo=UTC),
        name="Persisted object",
        polymorphic_discriminator="generic_instance",
        category="message",
        type="webhook",
        subtype="event",
        bstatus="active",
        old_value=None,
        new_value='{"name":"Persisted object"}',
    )

    def query_audit(_session, **kwargs):
        captured.append(kwargs)
        return [entry]

    monkeypatch.setattr("daylily_tapdb.audit.query_audit_trail", query_audit)
    scoped = management._audit_payload(
        config_path="/tmp/explicit-config.yaml",
        user={
            "username": "person@example.test",
            "role": "user",
            "actor_issuer": "host",
            "actor_subject": "subject",
        },
        euid="<persisted-object-euid>",
        changed_by="someone-else@example.test",
        operation_type=" update ",
        limit=25,
    )
    assert (
        scoped["warning"] == "Non-admin users can view only their own audit activity."
    )
    assert scoped["can_query_any_actor"] is False
    assert captured[-1] == {
        "changed_by": None,
        "actor_issuer": "host",
        "actor_subject": "subject",
        "euid": "<persisted-object-euid>",
        "operation_type": "UPDATE",
        "limit": 25,
    }
    assert scoped["items"][0]["euid"] == "<persisted-object-euid>"

    unrestricted = management._audit_payload(
        config_path="/tmp/explicit-config.yaml",
        user={"email": "admin@example.test", "role": "admin"},
        euid="",
        changed_by="person@example.test",
        operation_type="ALL",
        limit=50,
    )
    assert unrestricted["warning"] is None
    assert unrestricted["can_query_any_actor"] is True
    assert captured[-1]["changed_by"] == "person@example.test"
    assert captured[-1]["operation_type"] is None

    with pytest.raises(ValueError, match="operation_type must be"):
        management._audit_payload(
            config_path="/tmp/explicit-config.yaml",
            user={"username": "admin@example.test", "role": "admin"},
            euid="",
            changed_by="",
            operation_type="UPSERT",
            limit=50,
        )


def test_canonical_overview_audit_help_and_inventory_routes_are_self_contained(
    canonical_gui_client, monkeypatch
):
    overview = {
        "counts": {"templates": 2, "instances": 3, "lineages": 4},
        "total": 9,
    }
    audit = {
        "items": [],
        "filters": {
            "euid": "",
            "changed_by": "",
            "operation_type": "ALL",
            "limit": 50,
        },
        "can_query_any_actor": True,
        "warning": None,
    }
    inventory = {
        "database_name": "tapdb_database",
        "active_schema": "tapdb_app",
        "search_path": ["tapdb_app"],
        "counts": {},
        "schemas": ["tapdb_app"],
        "tables": [],
        "columns": {},
        "views": [],
        "materialized_views": [],
        "sequences": [],
        "functions": [],
        "triggers": [],
        "indexes": [],
    }
    monkeypatch.setattr(management, "_overview_payload", lambda **_kwargs: overview)
    monkeypatch.setattr(management, "_audit_payload", lambda **_kwargs: audit)
    monkeypatch.setattr(management, "_inventory_payload", lambda **_kwargs: inventory)

    assert "2" in canonical_gui_client.get("/").text
    assert canonical_gui_client.get("/admin/overview").status_code == 200
    assert canonical_gui_client.get("/api/admin/overview").json() == overview
    assert "Audit explorer" in canonical_gui_client.get("/audit").text
    assert canonical_gui_client.get("/api/audit").json() == audit
    assert "TapDB GUI guide" in canonical_gui_client.get("/help").text
    assert "tapdb_database" in canonical_gui_client.get("/admin/inventory").text
    assert canonical_gui_client.get("/api/admin/inventory").json() == inventory

    monkeypatch.setattr(
        management,
        "_audit_payload",
        lambda **_kwargs: (_ for _ in ()).throw(ValueError("invalid operation")),
    )
    assert canonical_gui_client.get("/audit").status_code == 422
    assert canonical_gui_client.get("/api/audit").status_code == 422
    monkeypatch.setattr(
        management,
        "_inventory_payload",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("inventory offline")),
    )
    assert "inventory offline" in canonical_gui_client.get("/admin/inventory").text
    unavailable = canonical_gui_client.get("/api/admin/inventory")
    assert unavailable.status_code == 503
    assert unavailable.json()["detail"] == "inventory offline"


def test_canonical_readiness_graph_and_repository_download_routes(
    canonical_gui_client, monkeypatch
):
    readiness = {
        "ready": True,
        "config_path": "/tmp/explicit-config.yaml",
        "client_id": "tapdb",
        "domain_code": "Z",
        "owner_repo_name": "daylily-tapdb",
        "public_domain_registry": {
            "repository": "example/registry",
            "version": "1.0",
            "index_url": "https://example.test/index.json",
        },
        "checks": [{"name": "config", "ok": True, "detail": "loaded"}],
    }
    monkeypatch.setattr(management, "_readiness_payload", lambda **_kwargs: readiness)
    monkeypatch.setattr(
        management,
        "get_db_config",
        lambda **_kwargs: {
            "client_id": "tapdb",
            "domain_code": "Z",
            "owner_repo_name": "daylily-tapdb",
        },
    )
    monkeypatch.setattr(
        management,
        "get_db",
        lambda _path: _GuiConnection(_GuiSession()),
    )

    assert canonical_gui_client.get("/admin/readiness").status_code == 200
    assert canonical_gui_client.get("/api/admin/readiness").json() == readiness
    graph_page = canonical_gui_client.get("/graph")
    assert graph_page.status_code == 200
    assert 'data-testid="tapdb-graph"' in graph_page.text
    graph_payload = canonical_gui_client.get("/api/graph").json()
    assert graph_payload["elements"] == {"nodes": [], "edges": []}

    monkeypatch.setattr(
        management,
        "repository_pack_bytes",
        lambda *_args, **_kwargs: b'{"templates":[]}',
    )
    download = canonical_gui_client.get("/api/templates/repository/download")
    assert download.status_code == 200
    assert download.content == b'{"templates":[]}'
    assert "attachment" in download.headers["content-disposition"]

    monkeypatch.setattr(
        management,
        "repository_pack_bytes",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(LookupError("missing")),
    )
    assert (
        canonical_gui_client.get("/api/templates/repository/download").status_code
        == 404
    )
    monkeypatch.setattr(
        management,
        "repository_pack_bytes",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("invalid")),
    )
    assert (
        canonical_gui_client.get("/api/templates/repository/download").status_code
        == 400
    )


def test_canonical_rooted_graph_forwards_the_requested_edge_limit(
    canonical_gui_client, monkeypatch
):
    root = SimpleNamespace(euid="persisted-root")
    captured = {}
    monkeypatch.setattr(
        management,
        "get_db_config",
        lambda **_kwargs: {
            "client_id": "tapdb",
            "tenant_id": "00000000-0000-0000-0000-000000000001",
            "additional_tenant_ids": ["00000000-0000-0000-0000-000000000002"],
        },
    )
    monkeypatch.setattr(
        management,
        "get_db",
        lambda _path: _GuiConnection(_GuiSession()),
    )

    def build_graph(_obj, **kwargs):
        captured.update(kwargs)
        return {
            "elements": {"nodes": [], "edges": []},
            "meta": {"effective_limits": {"max_edges": kwargs["max_edges"]}},
        }

    monkeypatch.setattr(management, "read_graph", build_graph)

    response = canonical_gui_client.get(
        "/api/graph",
        params={"start_euid": root.euid, "max_edges": 1},
    )

    assert response.status_code == 200
    assert captured["start_euid"] == root.euid
    assert captured["max_edges"] == 1
    assert captured["tenant_scope"] == frozenset(
        {
            None,
            "00000000-0000-0000-0000-000000000001",
            "00000000-0000-0000-0000-000000000002",
        }
    )
    assert response.json()["meta"]["effective_limits"]["max_edges"] == 1


def test_canonical_governed_update_and_delete_api_retain_admin_operations(
    canonical_gui_client, monkeypatch
):
    connection = _GuiConnection(_GuiSession())
    monkeypatch.setattr(management, "get_db", lambda _path: connection)
    calls = []

    def update(_session, selector, changes, *, actor, dry_run, expected_revision):
        assert expected_revision == (None if dry_run else 1)
        calls.append(("update", selector.euid, changes, actor, dry_run))
        return {"status": "updated", "euid": selector.euid, "dry_run": dry_run}

    def delete(_session, selector, *, actor, dry_run, expected_revision):
        assert expected_revision == 2
        calls.append(("delete", selector.euid, actor, dry_run))
        return {"status": "deleted", "euid": selector.euid, "dry_run": dry_run}

    monkeypatch.setattr(management, "update_object", update)
    monkeypatch.setattr(management, "soft_delete_object", delete)
    preview = canonical_gui_client.patch(
        "/api/objects/<persisted-object-euid>",
        json={"changes": {"name": "Revised"}},
    )
    assert preview.json()["dry_run"] is True
    applied = canonical_gui_client.patch(
        "/api/objects/<persisted-object-euid>",
        json={
            "changes": {"name": "Revised"},
            "apply": True,
            "expected_revision": 1,
            "reason": "edit test",
        },
    )
    assert applied.json()["dry_run"] is False
    assert connection.attribution.actor_subject == "operator"
    assert connection.attribution.correction_reason == "edit test"
    deleted = canonical_gui_client.delete(
        "/api/objects/<persisted-object-euid>?apply=true&expected_revision=2"
    )
    assert deleted.json()["status"] == "deleted"
    assert calls[-1] == (
        "delete",
        "<persisted-object-euid>",
        "operator@example.test",
        False,
    )
    malformed = canonical_gui_client.patch(
        "/api/objects/<persisted-object-euid>", json={"changes": []}
    )
    assert malformed.status_code == 400

    for error, status in (
        (LookupError("missing"), 404),
        (PermissionError("denied"), 403),
        (ValueError("invalid"), 400),
    ):
        monkeypatch.setattr(
            management,
            "update_object",
            lambda *_args, _error=error, **_kwargs: (_ for _ in ()).throw(_error),
        )
        assert (
            canonical_gui_client.patch(
                "/api/objects/<persisted-object-euid>",
                json={"changes": {"name": "Revised"}},
            ).status_code
            == status
        )
        monkeypatch.setattr(
            management,
            "soft_delete_object",
            lambda *_args, _error=error, **_kwargs: (_ for _ in ()).throw(_error),
        )
        assert (
            canonical_gui_client.delete(
                "/api/objects/<persisted-object-euid>"
            ).status_code
            == status
        )


def test_canonical_gui_rejects_unknown_mutation_and_invalid_search_template_inputs(
    canonical_gui_client,
):
    with pytest.raises(HTTPException) as raised:
        management._reject_unknown_payload_fields({"unexpected": True}, allowed=set())
    assert getattr(raised.value, "status_code", None) == 400
    assert "unexpected" in str(getattr(raised.value, "detail", ""))

    invalid_search = canonical_gui_client.get("/api/search?record_type=unknown")
    assert invalid_search.status_code == 400
    invalid_template = canonical_gui_client.post("/api/templates/validate", json={})
    assert invalid_template.status_code == 200
    assert invalid_template.json()["valid"] is False
    assert "templates" in invalid_template.json()["issues"][0]["message"]
    assert "Field required" in invalid_template.json()["issues"][0]["message"]


def test_canonical_search_retains_combined_advanced_filters_and_forward_pagination(
    canonical_gui_client, monkeypatch
):
    monkeypatch.setattr(
        management,
        "get_db_config",
        lambda **_kwargs: {"client_id": "tapdb"},
    )
    monkeypatch.setattr(
        management,
        "get_db",
        lambda _path: _GuiConnection(_GuiSession()),
    )
    captured = []

    def search(_session, **kwargs):
        captured.append(kwargs)
        return {
            "items": [],
            "page": {"limit": 25, "returned": 0, "next_cursor": "next-cursor"},
            "filters": kwargs,
        }

    monkeypatch.setattr(management, "search_objects", search)
    response = canonical_gui_client.get(
        "/search?record_type=instance&name_like=Sample&euid_like=ABC&category=data"
    )
    assert response.status_code == 200
    assert 'name="name_like" value="Sample"' in response.text
    assert 'name="euid_like" value="ABC"' in response.text
    assert "Next page" in response.text
    assert captured == []
    assert 'data-api="/api/search"' in response.text
    assert 'action="/api/dag/combined/v1/search"' in response.text
    for name in ("euid", "tenant_id", "relationship_type", "limit"):
        assert f'name="{name}"' in response.text

    api = canonical_gui_client.get(
        "/api/search?record_type=instance&name_like=Sample&euid_like=ABC"
        "&tenant_id=00000000-0000-0000-0000-000000000001&relationship_type=contains"
    )
    assert api.status_code == 200
    assert api.json()["page"]["next_cursor"] == "next-cursor"
    assert captured[-1]["tenant_id"] == "00000000-0000-0000-0000-000000000001"
    assert captured[-1]["relationship_type"] == "contains"
    assert captured[-1]["name_like"] == "Sample"
    assert captured[-1]["euid_like"] == "ABC"


@pytest.fixture
def native(monkeypatch):
    """Use the real 4.x flow, challenge, browser and signed-cookie code, with no network."""
    auth = auth_routes.native_auth
    service = Mock()
    client = CognitoAdminClient(
        user_pool_id="us-east-1_Fixture",
        region="us-east-1",
        app_client_id="fixture",
        app_client_secret="confidential-fixture",
        client=service,
    )
    pool = SimpleNamespace(
        callback_url="https://localhost/auth/callback",
        domain="tenant.auth.example",
        app_client_secret=client.app_client_secret,
    )
    actor = {
        "uid": 17,
        "username": "person",
        "email": "person@example.com",
        "role": "user",
        "is_active": True,
        "require_password_change": False,
    }
    result = SimpleNamespace(
        target="local",
        actor=actor,
        service=service,
        pool=pool,
        settings={"auth_mode": "tapdb", "session_secret": "x" * 32},
        claims={"email": actor["email"], "name": "Person", "email_verified": True},
        access_subject="account-subject",
        issuer="https://issuer.example",
        tokens={
            "IdToken": "private-id",
            "AccessToken": "private-access",
            "RefreshToken": "private-refresh",
            "ExpiresIn": 600,
        },
        resolve=Mock(return_value=None),
        provision=Mock(return_value=actor),
        current=Mock(return_value=actor),
        recorded=Mock(),
    )
    service.admin_initiate_auth.return_value = {"AuthenticationResult": result.tokens}
    service.admin_respond_to_auth_challenge.return_value = {
        "AuthenticationResult": result.tokens
    }
    result.http = Mock(
        side_effect=lambda *_a, **_kw: io.BytesIO(
            json.dumps(
                {
                    "id_token": result.tokens["IdToken"],
                    "access_token": result.tokens["AccessToken"],
                }
            ).encode()
        )
    )
    monkeypatch.setattr("urllib.request.urlopen", result.http)
    monkeypatch.setattr(auth, "_admin_settings", lambda: result.settings)
    monkeypatch.setattr(auth, "native_session_target", lambda: result.target)
    monkeypatch.setattr(auth, "get_user_by_uid", result.current)
    monkeypatch.setattr(auth, "get_cognito_admin_client", lambda: client)
    monkeypatch.setattr(auth_routes, "get_cognito_admin_client", lambda: client)
    monkeypatch.setattr(
        auth_routes, "get_db_config", lambda: {"client_id": "gui-tests"}
    )
    monkeypatch.setattr(auth_routes, "get_user_by_username", result.resolve)
    monkeypatch.setattr(auth_routes, "get_or_create_user_from_email", result.provision)
    monkeypatch.setattr(auth_routes, "update_last_login", result.recorded)
    monkeypatch.setattr(auth_routes, "resolve_tapdb_pool_config", lambda: pool)
    monkeypatch.setattr(
        auth_routes,
        "get_cognito_token_verifier",
        lambda: CognitoVerifier(
            region=client.region,
            user_pool_id=client.user_pool_id,
            client_id=client.app_client_id,
        ),
    )

    def verify_id(self, token, *, access_token):
        assert token == "private-id" and access_token == "private-access"
        return VerifiedIdentity(
            result.issuer,
            "account-subject",
            self.client_id,
            2_000_000_000,
            result.claims,
        )

    def verify_access(self, token, *, required_scopes):
        assert token == "private-access" and required_scopes == frozenset()
        return VerifiedAccess(
            result.issuer,
            result.access_subject,
            self.client_id,
            2_000_000_000,
            frozenset(),
            {},
        )

    monkeypatch.setattr(CognitoVerifier, "verify_id", verify_id)
    monkeypatch.setattr(CognitoVerifier, "verify_access", verify_access)
    app = FastAPI()
    app.include_router(create_tapdb_gui_auth_router(templates=_build_templates(None)))

    @app.get("/current")
    async def current(request: Request):
        return await auth.get_current_user(request)

    with TestClient(
        app, base_url="https://localhost", follow_redirects=False
    ) as browser:
        result.browser = browser
        yield result


def _login(native):
    return native.browser.post(
        "/login", data={"username": native.actor["email"], "password": "temporary-pass"}
    )


def _begin_challenge(native):
    native.service.admin_initiate_auth.return_value = {
        "ChallengeName": "NEW_PASSWORD_REQUIRED",
        "Session": "private-session",
        "ChallengeParameters": {"USER_ID_FOR_SRP": "canonical-user"},
    }
    response = _login(native)
    assert response.headers["location"] == "/change-password"
    assert "private-session" not in response.headers["set-cookie"]
    assert native.browser.get("/current").json() is None
    native.provision.assert_not_called()
    native.recorded.assert_not_called()


def _change(native, **fields):
    return native.browser.post(
        "/change-password",
        data={
            "new_password": "replacement",
            "confirm_password": "replacement",
            **fields,
        },
    )


def test_login_provisions_verified_actor_and_stores_no_provider_credentials(native):
    response = _login(native)
    assert response.status_code == 302 and response.headers["location"] == "/"
    cookies = response.headers["set-cookie"]
    assert "__Host-tapdb-native-v4=" in cookies
    assert "Secure" in cookies and "HttpOnly" in cookies
    assert "private-" not in cookies
    assert native.provision.call_args.args == ("person@example.com",)
    opts = native.provision.call_args.kwargs
    assert opts["display_name"] == "Person" and opts["role"] == "user"
    assert opts["attribution"].actor_issuer == native.issuer
    assert opts["attribution"].actor_subject == "account-subject"
    native.recorded.assert_called_once_with(17)
    assert native.browser.get("/current").json() == native.actor
    native.actor.update(role="admin")
    assert native.browser.get("/current").json()["role"] == "admin"
    native.actor.update(is_active=False)
    assert native.browser.get("/current").json() is None
    native.current.return_value = None
    assert native.browser.get("/current").json() is None


def test_existing_alias_maps_only_to_the_verified_local_actor(native):
    native.actor["require_password_change"] = True
    native.resolve.return_value = native.actor
    response = native.browser.post(
        "/login", data={"username": "person", "password": "pw"}
    )
    assert response.headers["location"] == "/change-password"
    assert native.browser.get("/login").headers["location"] == "/change-password"
    auth = native.service.admin_initiate_auth.call_args.kwargs["AuthParameters"]
    assert auth["USERNAME"] == native.actor["email"]
    assert auth["SECRET_HASH"]
    native.provision.assert_not_called()


def test_disabled_local_alias_blocks_verified_email_reenrollment(native):
    native.resolve.side_effect = [None, {**native.actor, "is_active": False}]
    assert "Invalid username or password" in _login(native).text
    assert native.resolve.call_args.kwargs == {"include_inactive": True}
    native.provision.assert_not_called()
    native.recorded.assert_not_called()


def test_alias_without_a_mailbox_cannot_select_a_password_account(native):
    native.resolve.return_value = {**native.actor, "email": None}
    response = native.browser.post(
        "/login", data={"username": "person", "password": "pw"}
    )
    assert "Invalid username or password" in response.text
    native.service.admin_initiate_auth.assert_not_called()


def test_native_enrollment_requires_cognito_access_evidence(native):
    identity = VerifiedIdentity(
        native.issuer, "account-subject", "fixture", 2_000_000_000, native.claims
    )
    with pytest.raises(AccessDenied, match="Cognito access evidence"):
        auth_routes._resolve(VerifiedLogin(identity=identity, access=None))
    native.resolve.assert_not_called()
    native.provision.assert_not_called()


@pytest.mark.parametrize("username,password", [("", "x"), (" ", "x"), ("abc", "")])
def test_login_missing_credentials_cannot_reach_the_identity_provider(
    native, username, password
):
    response = native.browser.post(
        "/login", data={"username": username, "password": password}
    )
    assert "Invalid username or password" in response.text
    native.service.admin_initiate_auth.assert_not_called()


@pytest.mark.parametrize(
    "claims",
    [
        {"email_verified": False},
        {"email_verified": "true"},
        {"email": None},
        {"email": "other@example.com"},
    ],
)
def test_login_rejects_unverified_or_substituted_email_before_provisioning(
    native, claims
):
    native.claims.update(claims)
    assert "Invalid username or password" in _login(native).text
    assert native.browser.get("/current").json() is None
    native.provision.assert_not_called()
    native.recorded.assert_not_called()


@pytest.mark.parametrize(
    "invalid", ["missing", "subjects", "revoked", "offline", "inactive", "audit"]
)
def test_login_fails_closed_without_secrets_in_error_pages(
    native, monkeypatch, invalid
):
    if invalid == "missing":
        native.tokens.pop("AccessToken")
    elif invalid == "subjects":
        native.access_subject = "other"
    elif invalid == "revoked":
        monkeypatch.setattr(
            CognitoVerifier,
            "verify_access",
            Mock(side_effect=InvalidCredentials("private-detail")),
        )
    elif invalid == "offline":
        native.service.admin_initiate_auth.side_effect = Unavailable("private-detail")
    elif invalid == "inactive":
        native.actor["is_active"] = False
    else:
        native.recorded.side_effect = RuntimeError("private-detail")
    response = _login(native)
    assert "Invalid username or password" in response.text
    assert "private-" not in response.text
    assert native.browser.get("/current").json() is None


def test_login_requires_native_signing_key_before_requesting_password_auth(native):
    native.settings["session_secret"] = "short"
    response = _login(native)
    assert response.status_code == 503 and "admin.session.secret" in response.text
    native.service.admin_initiate_auth.assert_not_called()


def test_production_native_gui_rejects_short_signing_key_at_startup(monkeypatch):
    monkeypatch.setattr(
        gui_router,
        "get_admin_settings",
        lambda **_: {
            "auth_mode": "tapdb",
            "production_like": True,
            "session_secret": "short",
        },
    )
    with pytest.raises(Unavailable, match="admin.session.secret"):
        gui_router.create_tapdb_gui_app(config_path="/fixture.yaml")


def test_signed_session_rejects_tampering_and_fails_closed_on_store_outage(native):
    _login(native)
    key = auth_routes.native_auth.SESSION_COOKIE_NAME
    original = native.browser.cookies[key]
    native.browser.cookies.clear()
    native.browser.cookies.set(key, original + "x")
    assert native.browser.get("/current").json() is None
    native.browser.cookies.set(key, original)
    native.current.side_effect = OSError("database-detail")
    response = native.browser.get("/current")
    assert response.status_code == 503 and "database-detail" not in response.text


def test_challenge_uses_canonical_username_and_is_consumed_only_once(native):
    _begin_challenge(native)
    page = native.browser.get("/change-password")
    assert (
        "person@example.com" in page.text and 'name="current_password"' not in page.text
    )
    assert "at least 8" in _change(native, new_password="short").text
    assert "do not match" in _change(native, confirm_password="different").text
    key = auth_routes._CHALLENGE_COOKIE
    previous = native.browser.cookies[key]
    assert _change(native).headers["location"] == "/"
    assert key not in native.browser.cookies
    call = native.service.admin_respond_to_auth_challenge.call_args.kwargs
    assert call["Session"] == "private-session"
    assert call["ChallengeResponses"]["USERNAME"] == "canonical-user"
    assert native.browser.get("/current").json()["uid"] == 17
    native.browser.cookies.clear()
    native.browser.cookies.set(key, previous)
    assert _change(native).headers["location"] == "/login"
    native.service.admin_respond_to_auth_challenge.assert_called_once()


@pytest.mark.parametrize(
    "outcome", ["wrong-target", "expired", "followup", "provider-denied"]
)
def test_pending_challenge_cannot_cross_targets_expire_or_grant_access(
    native, monkeypatch, outcome
):
    _begin_challenge(native)
    if outcome == "wrong-target":
        native.target = "another"
    elif outcome == "expired":
        monkeypatch.setattr("admin.login_attempts.time", lambda: 2**40)
    elif outcome == "provider-denied":
        native.service.admin_respond_to_auth_challenge.side_effect = InvalidCredentials(
            "private"
        )
    else:
        native.service.admin_respond_to_auth_challenge.return_value = {
            "ChallengeName": "SOFTWARE_TOKEN_MFA",
            "Session": "another",
        }
    response = _change(native)
    if outcome in ("wrong-target", "expired"):
        assert response.headers["location"] == "/login"
        native.service.admin_respond_to_auth_challenge.assert_not_called()
    else:
        assert "Password update failed" in response.text
    native.target = "local"
    assert native.browser.get("/change-password").headers["location"] == "/login"
    native.provision.assert_not_called()
    native.recorded.assert_not_called()


@pytest.mark.parametrize(
    "challenge,session", [("NEW_PASSWORD_REQUIRED", ""), ("SMS_MFA", "pending")]
)
def test_login_refuses_unknown_or_incomplete_challenges(native, challenge, session):
    native.service.admin_initiate_auth.return_value = {
        "ChallengeName": challenge,
        "Session": session,
    }
    assert "Invalid username or password" in _login(native).text
    assert native.browser.get("/change-password").headers["location"] == "/login"


def test_authenticated_change_password_gets_one_fresh_grant(native):
    _login(native)
    native.tokens.pop("RefreshToken")
    assert 'name="current_password"' in native.browser.get("/change-password").text
    assert "Current password is required" in _change(native).text
    result = _change(native, current_password="present")
    assert "Password changed successfully" in result.text
    assert "private-" not in result.text
    assert native.service.admin_initiate_auth.call_count == 2
    native.service.change_password.assert_called_once_with(
        AccessToken="private-access",
        PreviousPassword="present",
        ProposedPassword="replacement",
    )


def test_rejected_password_change_does_not_reuse_the_grant(native):
    _login(native)
    native.service.change_password.side_effect = InvalidCredentials("private-denial")
    failure = _change(native, current_password="present")
    assert "Password update failed" in failure.text
    assert "private-" not in failure.text
    native.service.change_password.side_effect = None
    native.service.admin_initiate_auth.side_effect = Unavailable("offline")
    assert "Password update failed" in _change(native, current_password="present").text
    native.service.change_password.assert_called_once()


@pytest.mark.parametrize("case", ["subject", "email", "missing-expiry", "challenge"])
def test_change_password_refuses_a_different_or_incomplete_identity(native, case):
    _login(native)
    if case == "subject":
        native.access_subject = "another"
    if case == "email":
        native.claims["email"] = "another@example.com"
    if case == "missing-expiry":
        native.tokens.pop("ExpiresIn")
    if case == "challenge":
        native.service.admin_initiate_auth.return_value = {
            "ChallengeName": "NEW_PASSWORD_REQUIRED",
            "Session": "pending",
        }
    response = _change(native, current_password="present")
    assert "Password update failed" in response.text
    native.service.change_password.assert_not_called()


def _begin_oauth(native, destination="/"):
    response = native.browser.get("/auth/login", params={"next": destination})
    assert response.status_code == 303
    data = parse_qs(urlsplit(response.headers["location"]).query)
    assert data["identity_provider"] == ["Google"]
    assert data["code_challenge_method"] == ["S256"]
    assert data["code_challenge"] and "code_verifier" not in data
    native.claims["nonce"] = data["nonce"][0]
    return data["state"][0]


def _callback(native, state, code="code"):
    return native.browser.get("/auth/callback", params={"state": state, "code": code})


@pytest.mark.parametrize(
    "destination", ["//evil.example", "https://evil.example", "/%2fexample"]
)
def test_oauth_state_is_exact_and_post_auth_redirect_cannot_leave_tapdb(
    native, destination
):
    state = _begin_oauth(native, destination)
    assert "OAuth login failed" in _callback(native, state + "x").text
    native.http.assert_not_called()
    result = _callback(native, state)
    assert result.status_code == 303 and result.headers["location"] == "/"
    fields = parse_qs(native.http.call_args.args[0].data.decode())
    assert fields["code_verifier"] and fields["client_secret"]
    assert native.browser.get("/current").json()["uid"] == 17
    assert "OAuth login failed" in _callback(native, state).text
    native.http.assert_called_once()


@pytest.mark.parametrize(
    "case",
    [
        "target",
        "cookie",
        "callback",
        "nonce",
        "subject",
        "unverified",
        "provider",
        "missing-code",
    ],
)
def test_oauth_denies_mismatched_identity_state_and_unavailable_exchange(native, case):
    state = _begin_oauth(native, "/search")
    if case == "target":
        native.target = "changed"
    elif case == "cookie":
        native.browser.cookies.clear()
    elif case == "callback":
        native.pool.callback_url = "https://different.example/auth/callback"
    elif case == "nonce":
        native.claims["nonce"] = "another"
    elif case == "subject":
        native.access_subject = "another"
    elif case == "unverified":
        native.claims["email_verified"] = False
    elif case == "provider":
        native.http.side_effect = OSError("private-provider-error")
    response = _callback(native, state, "" if case == "missing-code" else "code")
    assert "OAuth login failed" in response.text
    assert "private-" not in response.text
    native.provision.assert_not_called()
    native.recorded.assert_not_called()
    if case in ("target", "cookie", "callback", "missing-code"):
        native.http.assert_not_called()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("domain", "http://wrong-origin.example"),
        ("callback_url", "http://example.com/auth/callback"),
        ("callback_url", "file:///tmp/local"),
    ],
)
def test_native_oauth_rejects_unsafe_endpoints_before_redirect(native, field, value):
    setattr(native.pool, field, value)
    response = native.browser.get("/auth/login")
    assert "OAuth login is unavailable" in response.text
    assert "location" not in response.headers
    native.http.assert_not_called()
    native.provision.assert_not_called()


def test_auth_pages_and_oauth_failure_decisions(native):
    assert "Email or username" in native.browser.get("/login").text
    assert "Create account" in native.browser.get("/signup").text
    response = native.browser.get(
        "/auth/callback?error=denied&error_description=private"
    )
    assert "private" not in response.text
    assert "OAuth login failed" in response.text


def test_safe_next_path_respects_an_embedded_root_path():
    request = Request({"type": "http", "root_path": "/tapdb"})
    assert auth_routes._safe_next_path(request, "/tapdb/search") == "/tapdb/search"
    assert auth_routes._safe_next_path(request, "https://evil.example") == "/tapdb/"
    assert auth_routes._safe_next_path(request, "/search") == "/tapdb/search"


def test_signup_uses_provider_verification_before_permitting_sign_in(native):
    form = {
        "email": native.actor["email"],
        "password": "new-password",
        "confirm_password": "new-password",
    }
    for invalid in (
        {"email": "bad"},
        {"password": "short"},
        {"confirm_password": "other"},
    ):
        assert native.browser.post("/signup", data=form | invalid).status_code == 200
    native.service.sign_up.assert_not_called()
    native.service.sign_up.return_value = {"UserConfirmed": False}
    assert "confirmation code" in native.browser.post("/signup", data=form).text
    native.service.admin_initiate_auth.assert_not_called()
    native.service.admin_create_user.assert_not_called()
    native.provision.assert_not_called()
    confirm = {"email": form["email"], "confirmation_code": "fixture"}
    native.service.confirm_sign_up.side_effect = InvalidCredentials("private")
    assert (
        "Account confirmation failed"
        in native.browser.post("/signup", data=confirm).text
    )
    native.service.confirm_sign_up.side_effect = None
    assert native.browser.post("/signup", data=confirm).headers["location"] == "/login"
    assert native.browser.get("/current").json() is None
    native.service.sign_up.return_value = {"UserConfirmed": True}
    assert native.browser.post("/signup", data=form).headers["location"] == "/login"
    native.service.sign_up.side_effect = OSError("private")
    assert "Account creation failed" in native.browser.post("/signup", data=form).text


def test_logout_clears_the_signed_session_and_pending_challenge(native):
    _login(native)
    assert native.browser.get("/signup").headers["location"] == "/"
    assert native.browser.get("/auth/login").headers["location"] == "/"
    assert native.browser.get("/logout").headers["location"] == "/login"
    assert native.browser.get("/current").json() is None
    native.service.admin_initiate_auth.return_value = {
        "ChallengeName": "NEW_PASSWORD_REQUIRED",
        "Session": "private-session",
    }
    assert _login(native).headers["location"] == "/change-password"
    native.browser.get("/logout")
    assert _change(native).headers["location"] == "/login"
