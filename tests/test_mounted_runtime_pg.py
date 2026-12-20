"""Mounted TapDB contracts with an actual scoped login and PostgreSQL objects."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from daylily_tapdb import runtime_principal as rp
from daylily_tapdb.audit import query_audit_trail
from daylily_tapdb.external_references import (
    ExternalLinkSpec,
    ExternalReferenceService,
    TapDBObjectTarget,
)
from daylily_tapdb.gui import create_tapdb_gui_app
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.template import generic_template
from daylily_tapdb.security_context import (
    apply_transaction_context,
    invocation_attribution,
)
from daylily_tapdb.web import TapdbHostBridge
from daylily_tapdb.web.dag_v2 import DagV2Limits, mount_tapdb_dag_surfaces
from daylily_tapdb.web.runtime import dispose_all_runtime_engines, get_db
from tests.gui_browser import browser as browser
from tests.gui_browser import serve_gui, set_json_editor
from tests.test_runtime_principal_pg import _context, provision_governed_tenant
from tests.test_runtime_principal_pg import governed_tenant as governed_tenant
from tests.test_runtime_principal_pg import principal_database as principal_database


def _host_user(request: Request):
    identity = request.cookies.get("session")
    if identity not in {"editor", "reader"}:
        raise HTTPException(401, "Host session required")
    return {
        "username": identity,
        "email": f"{identity}@example.com",
        "role": "admin" if identity == "editor" else "user",
        "actor_kind": "human",
        "is_active": True,
        "actor_issuer": "test-host",
        "actor_subject": identity,
    }


@pytest.fixture
def mounted(principal_database, versioned_issuance_config, tmp_path):
    # Global template definitions and tenant instances have different scopes.
    # Only the provisioning fixture receives the operator configuration.
    cfg, actor, _ = provision_governed_tenant(
        {**principal_database, "allow_global_claims": True},
        versioned_issuance_config,
        tmp_path,
    )
    yield from _host(cfg, actor)


def _host(cfg, actor):
    path = Path(cfg["config_path"])
    config = {
        "meta": {
            "config_version": 4,
            **{
                key: cfg[key]
                for key in (
                    "client_id",
                    "database_name",
                    "owner_repo_name",
                    "issuance_profile",
                    "domain_registry_path",
                    "prefix_ownership_registry_path",
                    "governance_authorization",
                )
            },
        },
        "target": {
            "ui_port": 18911,
            **{
                key: cfg[key]
                for key in (
                    "engine_type",
                    "host",
                    "port",
                    "database",
                    "schema_name",
                    "user",
                    "password",
                    "domain_code",
                    "tenant_id",
                    "allow_global_claims",
                )
            },
        },
        "safety": {"safety_tier": "local", "destructive_operations": "blocked"},
    }
    path.write_text(yaml.safe_dump(config))
    path.chmod(0o600)
    app = FastAPI()
    bridge = TapdbHostBridge(
        auth_mode="host_session",
        service_name=cfg["client_id"],
        resolve_user=lambda request: {
            **_host_user(request),
            "tenant_id": str(cfg["tenant_id"]),
            "allow_global_claims": cfg["allow_global_claims"],
        },
    )
    app.mount("/tapdb", create_tapdb_gui_app(config_path=str(path), host_bridge=bridge))
    result = mount_tapdb_dag_surfaces(
        app,
        config_path=str(path),
        service_id=cfg["owner_repo_name"],
        display_name="Test host",
        auth_dependency=_host_user,
        limits=DagV2Limits(max_depth=2, max_nodes=20, max_search_page_size=5),
    )
    assert result.mounted, result.diagnostic
    try:
        with TestClient(app, base_url="https://localhost") as client:
            client.cookies.set("session", "editor")
            with get_db(str(path)) as db:
                db.app_username = "fixture"
                db.attribution = invocation_attribution()
                yield SimpleNamespace(
                    app=app,
                    client=client,
                    db=db,
                    tenant=cfg["tenant_id"],
                    actor=actor,
                    user=cfg["user"],
                )
    finally:
        dispose_all_runtime_engines()


def _pack(**changes):
    return {
        "templates": [
            {
                "name": "Carrier",
                "polymorphic_discriminator": "generic_template",
                "category": "container",
                "type": "rack",
                "subtype": "carrier",
                "version": "1.0",
                "instance_prefix": "GX",
                "instance_polymorphic_identity": "generic_instance",
                "json_addl": {"description": "private template label"},
                **changes,
            }
        ]
    }


def _publish(client, **changes):
    response = client.post("/tapdb/api/templates", json=_pack(**changes))
    assert response.status_code == 201, response.text
    (template,) = response.json()["templates"]
    return template["euid"]


def _instantiate(client, template):
    created = client.post(
        f"/tapdb/api/create/{template}",
        json={"name": "First carrier", "properties": {}, "create_children": False},
    )
    assert created.status_code == 201, created.text
    assert created.json()["template_euid"] == template
    return created.json()["instance_euid"]


def test_mounted_template_api_keeps_native_scope_and_actor(mounted):
    client = mounted.client
    template = _publish(client)
    instance = _instantiate(client, template)
    with mounted.db.session_scope() as session:
        definition = session.scalar(select(generic_template).filter_by(euid=template))
        item = session.scalar(select(generic_instance).filter_by(euid=instance))
        assert definition.tenant_id is None
        assert item.template_uid == definition.uid
        assert str(item.tenant_id) == mounted.tenant
        assert definition.issuer_app_code == item.issuer_app_code == "lab-owner"
        assert definition.domain_code == item.domain_code == "Z"
        for key in (template, instance):
            (entry,) = query_audit_trail(session, euid=key)
            assert entry.attribution["database_principal"] == mounted.user
            assert entry.attribution["actor_issuer"] == "test-host"
            assert entry.attribution["actor_subject"] == "editor"


def test_create_requires_highest_numeric_version_and_preserves_old_objects(mounted):
    client = mounted.client
    prior = _publish(client, version="1.9")
    first = _instantiate(client, prior)
    latest = _publish(client, version="1.10")
    refused = client.post(
        f"/tapdb/api/create/{prior}",
        json={"name": "Old version", "properties": {}, "create_children": False},
    )
    assert refused.status_code == 409
    assert refused.headers["X-TapDB-Error"] == "template_version"
    assert "1.9 is superseded. Highest version is 1.10" in refused.json()["detail"]
    _instantiate(client, latest)
    with mounted.db.session_scope() as session:
        row = session.scalar(select(generic_instance).filter_by(euid=first))
        assert row.parent_template.euid == prior


def test_mounted_editor_saves_real_template_and_can_instantiate(mounted, browser):
    with serve_gui(mounted.app) as url, browser.new_page() as page:
        page.context.add_cookies(
            [{"name": "session", "value": "editor", "url": url + "/"}]
        )
        response = page.goto(url + "/templates/new")
        assert response.status == 200
        set_json_editor(page, "#template-json", _pack())
        with page.expect_response(url + "/api/templates/validate") as validated:
            page.get_by_role("button", name="Validate").click()
        assert validated.value.json()["valid"] is True
        with page.expect_response(url + "/api/templates") as saved:
            page.get_by_role("button", name="Save").click()
        assert saved.value.status == 201, saved.value.text()
        (template,) = saved.value.json()["templates"]
        page.get_by_text("Saved 1 template(s).").wait_for()
        _instantiate(mounted.client, template["euid"])


def test_template_api_rejects_other_scopes_and_immutable_replacement(mounted):
    client = mounted.client
    client.cookies.set("session", "reader")
    assert client.post("/tapdb/api/templates", json=_pack()).status_code == 403
    client.cookies.set("session", "editor")
    for change in (
        {"issuer_app_code": "wrong-owner"},
        {"domain_code": "A"},
        {"tenant_id": mounted.tenant},
        {"instance_prefix": "ZZ"},
    ):
        rejected = client.post("/tapdb/api/templates", json=_pack(**change))
        assert rejected.status_code == 422, rejected.text
    original = _publish(client)
    conflict = client.post("/tapdb/api/templates", json=_pack(name="Replacement"))
    assert conflict.status_code == 409, conflict.text
    with mounted.db.session_scope() as session:
        assert (
            session.scalar(select(generic_template.name).filter_by(euid=original))
            == "Carrier"
        )


@pytest.fixture
def graph_host(governed_tenant, tmp_path):
    # The reference writer is tenant-only. Its operator provisions the global
    # definition before the host starts, using the same coordinates as the UI.
    cfg, actor, _ = governed_tenant
    with rp.operator_connection(cfg) as db:
        apply_transaction_context(
            db,
            replace(_context(cfg), allow_global_rows=True),
            assert_runtime_role=False,
        )
        db.execute(
            insert(generic_template.__table__).values(
                **_pack()["templates"][0],
                bstatus="active",
                is_singleton=False,
            )
        )
    grant = {
        "enabled": True,
        "template_version": "3.0",
        "reason": "Reference a persisted template of the other issuer",
        "receipt_path": tmp_path / "reference.json",
    }
    rp.set_object_reference_access(cfg, **grant)
    rp.set_object_reference_access(cfg, **grant, apply=True)
    yield from _host(cfg, actor)


def _store_flat(host, *records):
    # Application-owned JSON can be flat. Avoid the factory's default properties.
    with host.db.session_scope(commit=True) as session:
        template = session.scalars(
            select(generic_template).filter_by(subtype="carrier")
        ).one()
        items = [
            generic_instance(
                name=f"Rack {index}",
                template_uid=template.uid,
                tenant_id=UUID(host.tenant),
                category=template.category,
                type=template.type,
                subtype=template.subtype,
                version=template.version,
                json_addl=record,
                bstatus="active",
                is_singleton=False,
            )
            for index, record in enumerate(records)
        ]
        session.add_all(items)
        session.flush()
        return template.euid, [item.euid for item in items]


def _read(client, path, **params):
    response = client.get(path, params=params) if params else client.get(path)
    assert response.status_code == 200, response.text
    return response.json()


def _project(client, key):
    (hit,) = _read(client, "/api/dag/v2/search", euid=key)["items"]
    assert hit["euid"] == key
    detail = _read(client, hit["href"])
    graph = _read(client, hit["graph_href"] + "&depth=1&max_nodes=16")
    nodes = {row["data"]["euid"]: row["data"] for row in graph["elements"]["nodes"]}
    assert nodes[key] == detail
    return detail, graph


def test_flat_template_and_instance_keep_only_persisted_references(
    graph_host, current_reference_targets
):
    host = graph_host
    client = host.client
    client.cookies.clear()
    assert client.get("/api/dag/manifest").status_code == 401
    client.cookies.set("session", "editor")
    assert _read(client, "/api/dag/manifest")["service_id"] == "lab-owner"
    template, (instance,) = _store_flat(host, {"label": "private instance label"})
    for key, kind in ((template, "template"), (instance, "instance")):
        node, graph = _project(client, key)
        assert node["record_type"] == kind
        assert node["external_refs"] == node["external_identifiers"] == []
        assert node["properties"] == {}
        assert graph["meta"]["partial"] is False
        assert graph["elements"]["edges"] == []

    with host.db.session_scope(commit=True) as session:
        source = session.scalars(
            select(generic_instance).filter_by(euid=instance)
        ).one()
        assert source.json_addl == {"label": "private instance label"}
        outcome = ExternalReferenceService(session).attach(
            source,
            ExternalLinkSpec(
                target=TapDBObjectTarget(
                    "daylily-tapdb",
                    current_reference_targets[0],
                    target_euid_spec_version="2.0.0",
                    target_object_kind="template",
                ),
                relationship_type="references",
                assertion_authority="test-host",
                asserted_at=datetime.now(UTC),
                assertion_provenance="Account association",
            ),
            expected_source_revision=source.record_revision,
        )
        lineage, reference = outcome.lineage.euid, outcome.reference.euid
    node, graph = _project(client, instance)
    (link,) = node["external_refs"]
    assert link["target_service_id"] == "daylily-tapdb"
    assert link["target_object_euid"] == current_reference_targets[0]
    assert link["assertion_authority"] == "test-host"
    assert link["assertion_provenance"] == "Account association"
    assert link["external_reference_euid"] == reference
    assert link["lineage_euid"] == lineage
    (edge,) = graph["elements"]["edges"]
    assert edge["data"]["id"] == lineage


def test_dag_bounds_malformed_properties_and_pseudo_edges(graph_host):
    copied = {"object_euid": graph_host.actor.euid}
    blob = {"external_payload": {"tapdb_graph": {"edges": []}}}
    _, keys = _store_flat(
        graph_host,
        {"properties": []},
        copied,
        {"properties": copied},
        blob,
        {"properties": blob},
    )
    for index, key in enumerate(keys):
        node, graph = _project(graph_host.client, key)
        error = "invalid_node_contract" if index == 0 else "invalid_external_reference"
        assert node["traversal_boundary"]["code"] == error
        assert node["expandable"] is False
        assert node["external_refs"] == []
        assert graph["meta"]["node_errors"] == 1
        assert graph["elements"]["edges"] == []


def test_tenant_only_login_cannot_create_a_global_template(graph_host):
    response = graph_host.client.post("/tapdb/api/templates", json=_pack(version="2.0"))
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == (
        "PostgreSQL denied global template creation for this runtime login."
    )
    with graph_host.db.session_scope() as session:
        versions = select(generic_template.version).filter_by(subtype="carrier")
        assert session.scalars(versions).all() == ["1.0"]
