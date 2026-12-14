from __future__ import annotations

import re
import tomllib
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from daylily_tapdb.external_references import TAPDB_OBJECT_TEMPLATE_CODE
from daylily_tapdb.gui import create_tapdb_gui_app
from daylily_tapdb.models.audit import audit_log
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage
from daylily_tapdb.models.template import generic_template
from daylily_tapdb.web.bridge import TapdbHostBridge, TapdbHostNavLink


class _Related:
    def __init__(self, rows):
        self._rows = list(rows)

    def filter_by(self, **kwargs):
        return _Related(
            [
                row
                for row in self._rows
                if all(
                    getattr(row, key, None) == value for key, value in kwargs.items()
                )
            ]
        )

    def all(self):
        return list(self._rows)

    def count(self):
        return len(self._rows)

    def __iter__(self):
        return iter(self._rows)


class _Query:
    def __init__(self, rows):
        self._rows = list(rows)

    def filter_by(self, **kwargs):
        return _Query(
            [
                row
                for row in self._rows
                if all(
                    getattr(row, key, None) == value for key, value in kwargs.items()
                )
            ]
        )

    def filter(self, *args, **kwargs):
        del args, kwargs
        return self

    def order_by(self, *args, **kwargs):
        del args, kwargs
        return self

    def limit(self, value):
        return _Query(self._rows[: int(value)])

    def options(self, *args):
        return self

    def yield_per(self, size):
        return iter(self.all())

    def populate_existing(self):
        return self

    def one_or_none(self):
        if len(self._rows) > 1:
            raise RuntimeError("ambiguous in-memory lookup")
        return self.first()

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)

    def count(self):
        return len(self._rows)


class _Session:
    def __init__(self, rows):
        self.rows = rows
        self.added = []

    def query(self, model, *columns):
        if columns:
            model = model.class_
        return _Query(self.rows.get(model, []))

    def add(self, obj):
        self.added.append(obj)

    def execute(self, statement, params=None):
        if not hasattr(statement, "column_descriptions"):
            return SimpleNamespace(
                mappings=lambda: [],
            )
        entity = statement.column_descriptions[0]["entity"]
        bound = statement.compile().construct_params(params)
        value = next(iter(bound.values()))
        predicate = str(statement.whereclause)
        if ".machine_uuid " in predicate:
            field = "machine_uuid"
            value = str(value)
        elif ".uid " in predicate:
            field = "uid"
        else:
            field = "euid"
        matches = [
            row
            for row in self.rows.get(entity, [])
            if str(getattr(row, field, None)) == str(value)
        ]
        return SimpleNamespace(
            scalar_one_or_none=lambda: matches[0] if matches else None
        )

    def refresh(self, obj, *, with_for_update=False):
        if not with_for_update:
            obj.record_revision += 1

    def flush(self):
        for index, obj in enumerate(self.added, start=100):
            if getattr(obj, "record_revision", None) is None:
                obj.record_revision = 1
            if getattr(obj, "uid", None) is None:
                obj.uid = index
            if getattr(obj, "euid", None) is None:
                obj.euid = f"reference-row-{index}"


class _Conn:
    def __init__(self, session):
        self.session = session
        self.app_username = None
        self._bundle = SimpleNamespace(cfg={"client_id": "testclient"})

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    @contextmanager
    def session_scope(self, commit=False, *, isolation_level=None, read_only=False):
        del commit
        yield self.session


def _instance(euid, name, *, category="SMP", type_name="sample", subtype="tube"):
    obj = SimpleNamespace(
        euid_spec_version=None,
        __table__=generic_instance.__table__,
        issuer_app_code="daylily-tapdb",
        domain_code="Z",
        tenant_id=None,
        record_revision=1,
        uid=len(euid),
        euid=euid,
        name=name,
        template_uid=10,
        category=category,
        type=type_name,
        subtype=subtype,
        version="1.0",
        bstatus="active",
        is_deleted=False,
        json_addl={"properties": {"color": "blue"}},
        polymorphic_discriminator="generic_instance",
        created_dt=None,
        modified_dt=None,
    )
    obj.parent_of_lineages = _Related([])
    obj.child_of_lineages = _Related([])
    return obj


def _template(
    euid="persisted-template-euid",
    *,
    name="External Object Reference",
    category="reference",
    type_name="external_identifier",
    subtype="tapdb_object",
    prefix="XRF",
    json_addl=None,
    uid=10,
    validator_ref="UNIVERSAL_PASS@1",
    version="1.0",
):
    return SimpleNamespace(
        euid_spec_version=None,
        __table__=generic_template.__table__,
        issuer_app_code="daylily-tapdb",
        record_revision=1,
        uid=uid,
        euid=euid,
        name=name,
        domain_code="Z",
        category=category,
        type=type_name,
        subtype=subtype,
        version=version,
        instance_prefix=prefix,
        validator_ref=validator_ref,
        json_addl_schema=None,
        is_singleton=False,
        bstatus="active",
        is_deleted=False,
        json_addl=json_addl or {"properties": {"external_identifier": {}}},
        polymorphic_discriminator="generic_template",
        instance_polymorphic_identity="generic_instance",
        created_dt=None,
        modified_dt=None,
    )


def _repair_template():
    return _template(
        "repair-template-row",
        uid=99,
        name="Repair Record",
        category="evidence",
        type_name="repair",
        subtype="record",
        prefix="GVR",
        json_addl={"properties": {}},
    )


def _patch_gui_app_startup(monkeypatch):
    monkeypatch.setattr(
        "daylily_tapdb.gui.router.get_admin_settings",
        lambda **_kwargs: {
            "target_name": "test",
            "production_like": False,
            "auth_mode": "disabled",
            "session_secret": "test-session-secret",
            "allowed_origins": [],
        },
    )
    monkeypatch.setattr(
        "daylily_tapdb.gui.router.get_db_config",
        lambda **_kwargs: {
            "client_id": "testclient",
            "domain_code": "Z",
            "owner_repo_name": "daylily-tapdb",
            "issuance_profile": {"version": 1, "mode": "canonical"},
            "domain_registry_path": "daylily_tapdb/etc/domain_code_registry.json",
            "prefix_ownership_registry_path": (
                "daylily_tapdb/etc/prefix_ownership_registry.json"
            ),
        },
    )
    monkeypatch.setattr(
        "daylily_tapdb.gui.router.mount_tapdb_dag_surfaces",
        lambda *_args, **_kwargs: SimpleNamespace(mounted=True, diagnostic=None),
    )


def _client(monkeypatch, *, role="admin", session=None, nav_links=()):
    _patch_gui_app_startup(monkeypatch)
    if session is None:
        session = _Session(
            {
                generic_template: [
                    _template(
                        version=TAPDB_OBJECT_TEMPLATE_CODE.strip("/").split("/")[-1]
                    ),
                    _template(
                        "base23-template-row",
                        uid=12,
                        version="3.0",
                    ),
                    _template(
                        "persisted-opaque-template-euid",
                        uid=11,
                        name="Opaque External Identifier",
                        subtype="opaque",
                    ),
                ],
                generic_instance: [_instance("persisted-sample-euid", "Sample 1")],
                generic_instance_lineage: [],
                audit_log: [],
            }
        )

    def read_fixture_label(value, *, spec_version):
        assert spec_version == "1.0.1"
        assert any(
            value == row.euid
            for model in (generic_template, generic_instance, generic_instance_lineage)
            for row in session.rows.get(model, ())
        )

    for module in ("object_lookup", "object_operations"):
        monkeypatch.setattr(
            f"daylily_tapdb.services.{module}.parse_euid", read_fixture_label
        )
    monkeypatch.setattr(
        "daylily_tapdb.gui.router.get_db",
        lambda _config_path: _Conn(session),
    )
    monkeypatch.setattr(
        "daylily_tapdb.gui.router.get_db_config",
        lambda config_path: {
            "client_id": "testclient",
            "domain_code": "Z",
            "owner_repo_name": "daylily-tapdb",
            "issuance_profile": {"version": 1, "mode": "canonical"},
            "domain_registry_path": "daylily_tapdb/etc/domain_code_registry.json",
            "prefix_ownership_registry_path": "daylily_tapdb/etc/prefix_ownership_registry.json",
        },
    )
    bridge = TapdbHostBridge(
        auth_mode="host_session",
        login_url="/login",
        extra_stylesheets=("/static/host.css",),
        nav_links=tuple(nav_links),
        resolve_user=lambda _request: {
            "username": f"{role}@example.com",
            "actor_issuer": "host_fixture",
            "actor_subject": role,
            "email": f"{role}@example.com",
            "role": role,
        },
    )
    return TestClient(
        create_tapdb_gui_app(config_path="/tmp/tapdb-config.yaml", host_bridge=bridge),
        base_url="https://localhost",
    )


def test_gui_mount_redirects_unauthenticated_html_and_blocks_api(monkeypatch):
    _patch_gui_app_startup(monkeypatch)
    bridge = TapdbHostBridge(
        auth_mode="host_session",
        login_url="/login",
        resolve_user=lambda _request: None,
    )
    client = TestClient(
        create_tapdb_gui_app(config_path="/tmp/tapdb-config.yaml", host_bridge=bridge),
        base_url="https://localhost",
    )

    assert client.get("/", follow_redirects=False).status_code == 302
    response = client.get("/api/search", follow_redirects=False)
    assert response.status_code == 401
    assert response.json()["detail"] == "host_session_required"


def test_gui_mounted_api_blocks_unauthenticated_with_json_401(monkeypatch):
    _patch_gui_app_startup(monkeypatch)
    bridge = TapdbHostBridge(
        auth_mode="host_session",
        login_url="/login",
        resolve_user=lambda _request: None,
    )
    host = FastAPI()
    host.mount(
        "/tapdb",
        create_tapdb_gui_app(config_path="/tmp/tapdb-config.yaml", host_bridge=bridge),
    )
    client = TestClient(host, base_url="https://localhost")

    html_response = client.get("/tapdb/search", follow_redirects=False)
    api_response = client.get("/tapdb/api/search", follow_redirects=False)

    assert html_response.status_code == 302
    assert html_response.headers["location"] == "/login"
    assert api_response.status_code == 401
    assert api_response.json()["detail"] == "host_session_required"


def test_gui_search_page_uses_host_css_and_root_safe_links(monkeypatch):
    client = _client(monkeypatch)

    response = client.get("/search?q=sample")

    assert response.status_code == 200
    assert "/static/host.css" in response.text
    assert "/object/persisted-sample-euid" in response.text
    assert "Sample 1" in response.text


def test_gui_shell_deduplicates_host_and_builtin_nav_links(monkeypatch):
    client = _client(
        monkeypatch,
        nav_links=(
            TapdbHostNavLink("Search", "/search"),
            TapdbHostNavLink("Templates", "/templates"),
            TapdbHostNavLink("Support", "/support"),
            TapdbHostNavLink("Meridian", "/admin/meridian"),
            TapdbHostNavLink("Metrics", "/admin/metrics"),
        ),
    )

    response = client.get("/search")

    assert response.status_code == 200
    nav = re.search(r"<nav>(.*?)</nav>", response.text, re.DOTALL)
    assert nav is not None
    nav_html = nav.group(1)
    assert nav_html.count(">Search</a>") == 1
    assert nav_html.count(">Templates</a>") == 1
    assert nav_html.count(">Meridian</a>") == 1
    assert nav_html.count(">Metrics</a>") == 1
    assert 'href="/support">Support</a>' in nav_html
    assert 'href="/admin/readiness">Readiness</a>' in nav_html


def test_gui_graph_page_includes_visual_viewer(monkeypatch):
    root = _instance("persisted-sample-euid", "Sample 1")
    child = _instance("child-row", "Child 1")

    monkeypatch.setattr(
        "daylily_tapdb.gui.router.find_object_by_euid",
        lambda session, euid: (root if euid == root.euid else None, "instance"),
    )
    monkeypatch.setattr(
        "daylily_tapdb.gui.router.build_graph_v2_payload",
        lambda obj, record_type, service_id, depth, max_nodes, max_edges, lineage_reader, tenant_scope: {
            "elements": {
                "nodes": [
                    {
                        "data": {
                            "id": root.euid,
                            "euid": root.euid,
                            "display_label": root.name,
                            "name": root.name,
                            "category": root.category,
                            "type": root.type,
                            "subtype": root.subtype,
                            "bstatus": root.bstatus,
                        }
                    },
                    {
                        "data": {
                            "id": child.euid,
                            "euid": child.euid,
                            "display_label": child.name,
                            "name": child.name,
                            "category": child.category,
                            "type": child.type,
                            "subtype": child.subtype,
                            "bstatus": child.bstatus,
                        }
                    },
                ],
                "edges": [
                    {
                        "data": {
                            "id": "lineage-row",
                            "euid": "lineage-row",
                            "source": child.euid,
                            "target": root.euid,
                            "relationship_type": "contains",
                        }
                    }
                ],
            }
        },
    )
    client = _client(monkeypatch)

    response = client.get("/object/persisted-sample-euid/graph")

    assert response.status_code == 200
    assert 'data-testid="tapdb-graph"' in response.text
    assert "cytoscape@3.28.1" in response.text
    assert 'id="tapdb-graph-payload"' in response.text
    assert "<summary>Payload JSON</summary>" in response.text
    assert "No selection" in response.text


def test_gui_search_rejects_invalid_record_type(monkeypatch):
    client = _client(monkeypatch)

    response = client.get("/api/search?record_type=bad")

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid record_type: bad"


def test_gui_object_api_returns_detail_relationships_audit_and_refs(monkeypatch):
    client = _client(monkeypatch)

    response = client.get("/api/object/persisted-sample-euid")

    assert response.status_code == 200
    payload = response.json()
    assert payload["obj"]["euid"] == "persisted-sample-euid"
    assert payload["record_type"] == "instance"
    assert payload["relationships"] == {"parent_of": [], "child_of": []}
    assert payload["audit_rows"] == []
    assert payload["external_refs"] == []


def test_gui_object_page_links_visible_euids_to_canonical_details(monkeypatch):
    source = _instance("persisted-sample-euid", "Sample 1")
    child = _instance("child-row", "Child 1")
    lineage = SimpleNamespace(
        euid_spec_version=None,
        euid="lineage-row",
        relationship_type="contains",
        is_deleted=False,
        child_instance=child,
        parent_instance=source,
    )
    source.parent_of_lineages = _Related([lineage])
    child.child_of_lineages = _Related([lineage])
    session = _Session(
        {
            generic_template: [_template()],
            generic_instance: [source, child],
            generic_instance_lineage: [lineage],
            audit_log: [],
        }
    )
    client = _client(monkeypatch, session=session)

    response = client.get("/object/persisted-sample-euid")

    assert response.status_code == 200
    assert 'href="/object/persisted-sample-euid"' in response.text
    assert 'href="/object/lineage-row"' in response.text
    assert 'href="/object/child-row"' in response.text


def test_gui_admin_pages_require_admin(monkeypatch):
    client = _client(monkeypatch, role="user")

    response = client.get("/admin/meridian")

    assert response.status_code == 403
    assert response.json()["detail"] == "tapdb_gui_admin_required"


def test_gui_create_routes_require_admin(monkeypatch):
    client = _client(monkeypatch, role="user")

    page = client.get("/create/persisted-template-euid")
    post_page = client.post(
        "/create/persisted-template-euid",
        data={"name": "Link", "properties_json": "{}"},
    )
    post_api = client.post(
        "/api/create/persisted-template-euid",
        json={"name": "Link", "properties": {}},
    )

    assert page.status_code == 403
    assert post_page.status_code in {404, 405}
    assert post_api.status_code == 403


def test_gui_create_form_prefills_template_properties(monkeypatch):
    template = _template(
        euid="system-template-row",
        name="System User",
        category="actor",
        type_name="user",
        subtype="system",
        prefix="SYS",
        json_addl={
            "properties": {
                "login_identifier": "",
                "email": "",
                "role": "user",
            }
        },
    )
    session = _Session(
        {
            generic_template: [template],
            generic_instance: [],
            generic_instance_lineage: [],
            audit_log: [],
        }
    )
    client = _client(monkeypatch, session=session)

    response = client.get("/create/system-template-row")

    assert response.status_code == 200
    assert "actor/user/system/1.0" in response.text
    assert "login_identifier" in response.text
    assert "email" in response.text
    assert "role" in response.text
    assert "user" in response.text


def test_gui_template_validation_api_reports_valid_level2_template(monkeypatch):
    client = _client(monkeypatch)

    response = client.post(
        "/api/templates/validate",
        json={
            "templates": [
                {
                    "name": "Plate Template",
                    "polymorphic_discriminator": "generic_template",
                    "category": "container",
                    "type": "plate",
                    "subtype": "96well-generic",
                    "version": "1.0",
                    "instance_prefix": "PAT",
                    "instance_polymorphic_identity": "generic_instance",
                    "json_addl": {
                        "properties": {},
                        "instantiation_layouts": [
                            {
                                "relationship_type": "contains",
                                "name_pattern": "{parent_name}_{index}",
                                "child_templates": [
                                    {
                                        "template_code": "container/well/generic/1.0",
                                        "count": 96,
                                    }
                                ],
                            }
                        ],
                    },
                }
            ]
        },
    )

    assert response.status_code == 200
    assert response.json() == {"valid": True, "issues": []}


def test_gui_template_editor_includes_simple_builder(monkeypatch):
    client = _client(monkeypatch)

    response = client.get("/templates/new")

    assert response.status_code == 200
    assert 'data-testid="template-builder"' in response.text
    assert 'id="builder-generate-json"' in response.text
    assert 'data-builder-child-code value=""' in response.text
    assert "Child Instantiation" in response.text
    assert "data-tapdb-json-editor" in response.text
    assert 'data-json-editor-label="Template pack JSON"' in response.text


def test_gui_template_editor_can_seed_builder_from_template_euid(monkeypatch):
    seeded_template = _template(
        euid="seed-template-row",
        name="Seeded Plate",
        category="container",
        type_name="plate",
        subtype="seeded_plate",
        prefix="PAT",
        json_addl={
            "properties": {
                "display_name": "",
                "dimensions": {"rows": 8, "columns": 12},
            },
            "instantiation_layouts": [
                {
                    "relationship_type": "contains",
                    "child_templates": [
                        {
                            "template_code": "container/well/seeded/1.0",
                            "count": 96,
                        }
                    ],
                }
            ],
        },
    )
    session = _Session(
        {
            generic_template: [seeded_template],
            generic_instance: [],
            generic_instance_lineage: [],
            audit_log: [],
        }
    )
    client = _client(monkeypatch, session=session)

    response = client.get("/templates/new?seed_euid=seed-template-row")

    assert response.status_code == 200
    assert "Seeded Plate" in response.text
    assert 'id="builder-category" value="container"' in response.text
    assert 'id="builder-subtype" value="seeded_plate"' in response.text
    assert 'data-builder-property-key value="dimensions"' in response.text
    assert "{&#34;columns&#34;: 12, &#34;rows&#34;: 8}" in response.text
    assert 'value="container/well/seeded/1.0"' in response.text
    assert 'type="number" min="1" value="96"' in response.text
    assert "seed-template-row" in response.text


def test_gui_starter_requires_an_explicit_allocation_prefix():
    from daylily_tapdb.gui.router import (
        _example_template_pack,
        _validate_template_payload,
    )

    starter = _example_template_pack(instance_prefix="")
    assert _validate_template_payload(starter)
    payload = _example_template_pack(instance_prefix="PAT")
    assert _validate_template_payload(payload) == []
    (item,) = payload["templates"]
    assert item["instance_prefix"] == "PAT"
    assert item["category"] == "object"
    assert item["json_addl"]["instantiation_layouts"] == []


def test_gui_json_editor_asset_is_served_and_base_loads_it(monkeypatch):
    client = _client(monkeypatch)

    asset = client.get("/static/tapdb-json-editor.js")
    page = client.get("/templates/new")

    assert asset.status_code == 200
    assert "tapdb-json-editor" in asset.text
    assert "/static/tapdb-json-editor.js" in page.text
    assert "jsoneditor@10.4.3/dist/jsoneditor.min.js" in page.text
    assert "jsoneditor@10.4.3/dist/jsoneditor.min.css" in page.text


def test_gui_template_validate_get_renders_explicit_editor(monkeypatch):
    client = _client(monkeypatch)

    response = client.get("/templates/validate")

    assert response.status_code == 200
    assert "Use Validate after editing the template pack JSON." in response.text
    assert 'data-testid="template-builder"' in response.text


def test_gui_templates_page_renders_template_rows(monkeypatch):
    client = _client(monkeypatch)

    response = client.get("/templates")

    assert response.status_code == 200
    assert "External Object Reference" in response.text
    assert "persisted-template-euid" in response.text
    assert "/object/persisted-template-euid" in response.text
    assert "/create/persisted-template-euid" not in response.text
    assert "New Template Pack" not in response.text
    assert "Build New Template" in response.text
    assert "/templates/new?seed_euid=persisted-template-euid" in response.text


def test_gui_template_seed_requires_existing_template(monkeypatch):
    client = _client(monkeypatch)

    response = client.get("/templates/new?seed_euid=absent-row")

    assert response.status_code == 404
    assert response.json()["detail"] == "Template seed not found: absent-row"


def test_gui_template_authoring_validation_and_success(monkeypatch):
    client = _client(monkeypatch)
    payload = {
        "templates": [
            {
                "name": "Good",
                "polymorphic_discriminator": "generic_template",
                "category": "container",
                "type": "container",
                "subtype": "thing",
                "version": "1.0",
                "instance_prefix": "PAT",
                "instance_polymorphic_identity": "generic_instance",
                "json_addl": {},
            }
        ]
    }

    def fail_author(*args, **kwargs):
        raise ValueError("prefix is not assigned")

    monkeypatch.setattr("daylily_tapdb.gui.router.author_templates", fail_author)
    denied = client.post("/api/templates", json=payload)
    assert denied.status_code == 422
    assert "prefix is not assigned" in denied.text

    def author(session, pack, *, governance, issuance_profile):
        assert issuance_profile.version == 1
        assert pack["templates"][0]["name"] == "Good"
        return {"templates": [], "inserted": 1}

    monkeypatch.setattr("daylily_tapdb.gui.router.author_templates", author)
    created = client.post("/api/templates", json=payload)
    assert created.status_code == 201
    assert created.json()["inserted"] == 1

    def invalid_registry(**kwargs):
        raise ValueError("prefix_ownership_registry.json is invalid JSON")

    monkeypatch.setattr("daylily_tapdb.gui.router.get_db_config", invalid_registry)
    invalid = client.post("/api/templates", json=payload)
    assert invalid.status_code == 422
    assert "invalid JSON" in invalid.text


def test_gui_create_api_reports_factory_error(monkeypatch):
    def fail_factory(*args, **kwargs):
        raise ValueError("Missing login_identifier")

    monkeypatch.setattr(
        "daylily_tapdb.gui.router._create_instance_from_template", fail_factory
    )
    response = _client(monkeypatch).post(
        "/api/create/template-row",
        json={"name": "No Login", "properties": {}, "create_children": True},
    )
    assert response.status_code == 422
    assert "login_identifier" in response.text


def test_gui_home_is_the_operator_overview(monkeypatch):
    client = _client(monkeypatch)

    response = client.get("/")

    assert response.status_code == 200
    assert "Search" in response.text
    assert "Overview" in response.text
    assert "active templates" in response.text


def test_gui_create_non_template_euid_returns_clear_404(monkeypatch):
    session = _Session(
        {
            generic_template: [],
            generic_instance: [_instance("actor-row", "Instance not template")],
            generic_instance_lineage: [],
            audit_log: [],
        }
    )
    client = _client(monkeypatch, session=session)

    response = client.get("/create/actor-row")

    assert response.status_code == 404
    assert response.json()["detail"] == "Template not found: actor-row"


def test_gui_create_api_passes_child_instantiation_flag(monkeypatch):
    template = _template(
        "plate-template-row",
        name="Plate Template",
        category="container",
        type_name="plate",
        subtype="96well-generic",
        prefix="PAT",
    )
    session = _Session(
        {
            generic_template: [template],
            generic_instance: [],
            generic_instance_lineage: [],
            audit_log: [],
        }
    )
    created = SimpleNamespace(
        euid_spec_version=None, euid="plate-row", record_revision=1
    )

    class _Factory:
        def __init__(self, template_manager, *, domain_code):
            self.domain_code = domain_code

        def create_instance(
            self, session, template_code, name, properties, create_children, tenant_id
        ):
            assert tenant_id is None
            assert template_code == "container/plate/96well-generic/1.0/"
            assert name == "Plate API"
            assert properties == {"plate_type": "96-well"}
            assert create_children is True
            return created

    monkeypatch.setattr("daylily_tapdb.gui.router.InstanceFactory", _Factory)
    client = _client(monkeypatch, session=session)

    response = client.post(
        "/api/create/plate-template-row",
        json={
            "name": "Plate API",
            "properties": {"plate_type": "96-well"},
            "create_children": True,
        },
    )

    assert response.status_code == 201
    assert response.json() == {
        "template_euid": "plate-template-row",
        "template_code": "container/plate/96well-generic/1.0/",
        "instance_euid": "plate-row",
        "record_revision": 1,
        "create_children": True,
    }


def test_gui_metrics_page_reuses_metrics_context(monkeypatch):
    calls = {}

    def fake_metrics_context(target, *, limit, config_path):
        calls["target"] = target
        calls["limit"] = limit
        calls["config_path"] = config_path
        return SimpleNamespace(
            metrics_message="",
            metrics_enabled=True,
            metrics_file="tapdb-metrics.tsv",
            dropped_count=0,
            summary=SimpleNamespace(
                by_path=[
                    SimpleNamespace(
                        path="/tapdb/search",
                        method="GET",
                        count=4,
                        total_seconds=0.05,
                    )
                ]
            ),
        )

    monkeypatch.setattr(
        "daylily_tapdb.gui.router.build_metrics_page_context",
        fake_metrics_context,
    )
    client = _client(monkeypatch)

    response = client.get("/admin/metrics")

    assert response.status_code == 200
    assert "DB Metrics" in response.text
    assert "/tapdb/search" in response.text
    assert calls == {
        "target": "target",
        "limit": 5000,
        "config_path": str(Path("/tmp/tapdb-config.yaml").resolve()),
    }


def test_gui_metrics_api_reuses_metrics_context(monkeypatch):
    calls = {}

    def fake_metrics_context(target, *, limit, config_path):
        calls["target"] = target
        calls["limit"] = limit
        calls["config_path"] = config_path
        return {
            "metrics_enabled": True,
            "metrics_file": "tapdb-metrics.tsv",
            "dropped_count": 0,
            "summary": {
                "by_path": [
                    {
                        "path": "/tapdb/search",
                        "method": "GET",
                        "count": 4,
                        "total_seconds": 0.05,
                    }
                ]
            },
        }

    monkeypatch.setattr(
        "daylily_tapdb.gui.router.build_metrics_page_context",
        fake_metrics_context,
    )
    client = _client(monkeypatch)

    response = client.get("/api/admin/metrics?limit=100")

    assert response.status_code == 200
    assert response.json()["summary"]["by_path"][0]["path"] == "/tapdb/search"
    assert calls == {
        "target": "target",
        "limit": 100,
        "config_path": str(Path("/tmp/tapdb-config.yaml").resolve()),
    }


def test_gui_readiness_page_and_api_report_seeded_external_template(monkeypatch):
    client = _client(monkeypatch)
    actors = []
    original_scope = _Conn.session_scope

    @contextmanager
    def authenticated_scope(conn, **kwargs):
        actors.append(conn.app_username)
        with original_scope(conn, **kwargs) as session:
            yield session

    monkeypatch.setattr(_Conn, "session_scope", authenticated_scope)
    page = client.get("/admin/readiness")
    api = client.get("/api/admin/readiness")
    assert actors == ["admin@example.com", "admin@example.com"]

    assert page.status_code == 200
    assert "TapDB GUI ready: True" in page.text
    assert "canonical_external_reference_templates" in page.text
    assert api.status_code == 200
    payload = api.json()
    assert payload["ready"] is True
    assert payload["domain_code"] == "Z"
    assert payload["public_domain_registry"]["repository"].endswith(
        "lsmc-bio/meridian-registry"
    )
    assert payload["public_domain_registry"]["version"] == "0.1.1"
    checks = {check["name"]: check for check in payload["checks"]}
    assert checks["governance"]["ok"] is True
    assert "public registry 0.1.1" in checks["governance"]["detail"]
    assert checks["canonical_external_reference_templates"] == {
        "name": "canonical_external_reference_templates",
        "ok": True,
        "detail": (
            "reference/external_identifier/opaque/1.0/, "
            "reference/external_identifier/tapdb_object/2.0/, "
            "reference/external_identifier/tapdb_object/3.0/"
        ),
    }
    assert "meridian-registry" in page.text


def test_gui_meridian_validation_api_reports_prefix(monkeypatch):
    client = _client(monkeypatch)

    response = client.get("/api/admin/meridian/validate?prefix=XRF")

    assert response.status_code == 200
    payload = response.json()
    assert payload["domain_code"] == "Z"
    assert payload["prefix"] == "XRF"
    assert payload["prefix_owner"] == "daylily-tapdb"
    assert payload["public_domain_registry"]["version"] == "0.1.1"


def test_meridian_api_requires_a_declaration_and_excludes_database_settings(
    monkeypatch,
):
    client = _client(monkeypatch)
    path = "/api/admin/meridian/validate"
    no_version = client.get(path, params={"euid": "invalid"}).json()
    assert no_version["euid_error"] == "VERSION"
    assert "config" not in no_version
    assert "governance" not in no_version
    declared = client.get(
        path, params={"euid": "invalid", "spec_version": "2.0.0"}
    ).json()
    assert declared["spec_version"] == "2.0.0"
    assert declared["euid_error"] == "CHARACTER"
    assert declared["euid_valid"] is False


def test_gui_object_mutation_apis_preview_then_apply_with_receipts(monkeypatch):
    source = _instance("persisted-sample-euid", "Sample 1")
    parent = _instance("parent-row", "Parent 1")
    session = _Session(
        {
            generic_template: [_template(), _repair_template()],
            generic_instance: [source, parent],
            generic_instance_lineage: [],
            audit_log: [],
        }
    )
    client = _client(monkeypatch, session=session)

    identity_before = (source.uid, source.euid, source.template_uid, source.created_dt)
    json_preview = client.post(
        "/api/object/persisted-sample-euid/edit-json",
        json={"json_addl": {"properties": {"color": "red"}}, "reason": "correct color"},
    )
    name_preview = client.post(
        "/api/object/persisted-sample-euid/name",
        json={"name": "Sample 1 renamed"},
    )
    status_preview = client.post(
        "/api/object/persisted-sample-euid/status",
        json={"bstatus": "paused"},
    )
    assert json_preview.status_code == 200
    assert json_preview.json()["operation"] == "update"
    assert json_preview.json()["dry_run"] is True
    assert json_preview.json()["applied"] is False
    assert json_preview.json()["changes"]["json_addl"]["new"] == {
        "properties": {"color": "red"}
    }
    assert name_preview.status_code == 200
    assert name_preview.json()["dry_run"] is True
    assert status_preview.status_code == 200
    assert status_preview.json()["dry_run"] is True
    assert source.name == "Sample 1"
    assert source.bstatus == "active"
    assert source.json_addl == {"properties": {"color": "blue"}}
    assert session.added == []

    json_response = client.post(
        "/api/object/persisted-sample-euid/edit-json",
        json={
            "json_addl": {"properties": {"color": "red"}},
            "reason": "correct color",
            "expected_revision": 1,
            "apply": True,
        },
    )
    name_response = client.post(
        "/api/object/persisted-sample-euid/name",
        json={"name": "Sample 1 renamed", "apply": True, "expected_revision": 2},
    )
    status_response = client.post(
        "/api/object/persisted-sample-euid/status",
        json={"bstatus": "paused", "apply": True, "expected_revision": 3},
    )
    lineage_response = client.post(
        "/api/object/persisted-sample-euid/lineage",
        json={
            "related_euid": "parent-row",
            "expected_revision": 4,
            "related_expected_revision": 1,
            "direction": "parent",
            "relationship_type": "contains",
        },
    )

    assert json_response.status_code == 200
    assert json_response.json()["format"] == "tapdb.object-operation-receipt/v1"
    assert json_response.json()["euid"] == "persisted-sample-euid"
    assert json_response.json()["applied"] is True
    assert json_response.json()["changes"]["json_addl"] == {
        "old": {"properties": {"color": "blue"}},
        "new": {"properties": {"color": "red"}},
    }
    assert json_response.json()["actor"] == "admin@example.com"
    assert json_response.json()["record_revision"] == 2
    assert source.json_addl == {"properties": {"color": "red"}}
    assert name_response.status_code == 200
    assert name_response.json()["operation"] == "update"
    assert name_response.json()["applied"] is True
    assert name_response.json()["changes"]["name"] == {
        "old": "Sample 1",
        "new": "Sample 1 renamed",
    }
    assert source.name == "Sample 1 renamed"
    assert status_response.status_code == 200
    assert status_response.json()["operation"] == "update"
    assert status_response.json()["applied"] is True
    assert status_response.json()["changes"]["bstatus"] == {
        "old": "active",
        "new": "paused",
    }
    assert source.bstatus == "paused"
    assert (source.uid, source.euid, source.template_uid, source.created_dt) == (
        identity_before
    )
    assert lineage_response.status_code == 200
    assert lineage_response.json()["parent_euid"] == "parent-row"
    assert lineage_response.json()["child_euid"] == "persisted-sample-euid"
    assert lineage_response.json()["relationship_type"] == "contains"
    assert lineage_response.json()["v0_edge"]["compliance_status"] == "generic"
    assert lineage_response.json()["assessment"]["state"] == "valid_current"
    assert lineage_response.json()["assessment"]["subject_mutated"] is False
    assert len(session.added) == 1
    assert isinstance(session.added[0], generic_instance_lineage)
    assert source.record_revision == 4


def test_gui_object_editor_data_assessment_and_revalidation_are_ephemeral(monkeypatch):
    source = _instance("persisted-sample-euid", "Sample 1")
    session = _Session(
        {
            generic_template: [_template(validator_ref="CUSTOM_VALIDATOR@1")],
            generic_instance: [source],
            generic_instance_lineage: [],
            audit_log: [],
        }
    )
    client = _client(monkeypatch, session=session)

    page = client.get("/object/persisted-sample-euid")
    editor = client.get("/api/object/persisted-sample-euid/editor-data")
    assessment = client.post("/api/object/persisted-sample-euid/assess")
    revalidation = client.post("/api/object/persisted-sample-euid/revalidate")
    recommendations = client.get(
        "/api/object/persisted-sample-euid/repair-recommendations"
    )

    assert page.status_code == 200
    assert "Ephemeral assessment; repair evidence is explicit." in page.text
    assert "Save JSON" in page.text
    assert 'name="reason" required' in page.text
    assert 'data-api-kind="name"' in page.text
    assert 'data-api-kind="status"' in page.text
    assert 'name="expected_revision" value="1"' in page.text
    assert editor.status_code == 200
    assert editor.json()["validator_ref"] == "CUSTOM_VALIDATOR@1"
    assert editor.json()["assessment"]["subject_mutated"] is False
    assert assessment.status_code == 200
    assert assessment.json()["state"] == "not_evaluated_current"
    assert revalidation.status_code == 200
    assert revalidation.json()["revalidated"] is True
    assert recommendations.status_code == 200
    assert recommendations.json()["subject_mutated"] is False
    assert source.json_addl == {"properties": {"color": "blue"}}


def test_gui_repair_api_previews_then_applies_without_mutating_subject(monkeypatch):
    source = _instance("persisted-sample-euid", "Sample 1")
    session = _Session(
        {
            generic_template: [_template(), _repair_template()],
            generic_instance: [source],
            generic_instance_lineage: [],
            audit_log: [],
        }
    )
    client = _client(monkeypatch, session=session)

    preview = client.post(
        "/api/object/persisted-sample-euid/repairs",
        json={
            "reason": "correct color",
            "repair_payload": {"properties": {"color": "green"}},
        },
    )

    assert preview.status_code == 200, preview.text
    assert preview.json()["operation"] == "repair"
    assert preview.json()["dry_run"] is True
    assert preview.json()["applied"] is False
    assert preview.json()["changes"]["subject_mutated"] is False
    assert session.added == []
    assert source.json_addl == {"properties": {"color": "blue"}}

    response = client.post(
        "/api/object/persisted-sample-euid/repairs",
        json={
            "reason": "correct color",
            "repair_payload": {"properties": {"color": "green"}},
            "apply": True,
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["format"] == "tapdb.object-operation-receipt/v1"
    assert payload["euid"] == "persisted-sample-euid"
    assert payload["dry_run"] is False
    assert payload["applied"] is True
    assert payload["changes"]["subject_mutated"] is False
    assert payload["changes"]["repair_record"]["template_code"] == (
        "evidence/repair/record/1.0/"
    )
    assert session.added[0].json_addl["properties"]["repair_payload"] == {
        "properties": {"color": "green"}
    }
    assert source.json_addl == {"properties": {"color": "blue"}}


def test_gui_mutation_apis_reject_templates_even_when_apply_is_explicit(monkeypatch):
    template = _template()
    session = _Session(
        {
            generic_template: [template, _repair_template()],
            generic_instance: [],
            generic_instance_lineage: [],
            audit_log: [],
        }
    )
    client = _client(monkeypatch, session=session)

    name = client.post(
        f"/api/object/{template.euid}/name",
        json={"name": "Forbidden", "apply": True},
    )
    repair = client.post(
        f"/api/object/{template.euid}/repairs",
        json={"reason": "Forbidden", "repair_payload": {}, "apply": True},
    )

    assert name.status_code == 403
    assert repair.status_code == 403
    assert template.name == "External Object Reference"
    assert session.added == []


def test_gui_lineage_api_requires_v0_metadata_for_canonical_edges(monkeypatch):
    source = _instance("persisted-sample-euid", "Sample 1")
    parent = _instance("parent-row", "Parent 1")
    session = _Session(
        {
            generic_template: [_template()],
            generic_instance: [source, parent],
            generic_instance_lineage: [],
            audit_log: [],
        }
    )
    client = _client(monkeypatch, session=session)

    response = client.post(
        "/api/object/persisted-sample-euid/lineage",
        json={
            "related_euid": "parent-row",
            "expected_revision": 1,
            "related_expected_revision": 1,
            "direction": "parent",
            "relationship_type": "HOLDS_MATERIAL",
        },
    )

    assert response.status_code == 400
    assert "Canonical LSMC v0 edge writes require v0_edge metadata" in response.text


def test_gui_lineage_api_creates_v0_edge_with_evidence(monkeypatch):
    source = _instance("persisted-sample-euid", "Sample 1")
    parent = _instance("parent-row", "Parent 1")
    session = _Session(
        {
            generic_template: [_template()],
            generic_instance: [source, parent],
            generic_instance_lineage: [],
            audit_log: [],
        }
    )
    client = _client(monkeypatch, session=session)

    response = client.post(
        "/api/object/persisted-sample-euid/lineage",
        json={
            "related_euid": "parent-row",
            "expected_revision": 1,
            "related_expected_revision": 1,
            "direction": "parent",
            "relationship_type": "HOLDS_MATERIAL",
            "v0_edge": {
                "asserted_by_system": "tapdb-test",
                "evidence_refs": [{"euid": "evidence-row"}],
                "correlation_id": "corr-1",
                "causation_id": "cause-1",
                "edge_state": "active",
            },
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["v0_edge"]["compliance_status"] == "canonical"
    assert payload["v0_edge"]["edge_type"] == "HOLDS_MATERIAL"
    assert payload["v0_edge"]["semantic_source"]["euid"] == "parent-row"
    assert payload["v0_edge"]["semantic_target"]["euid"] == "persisted-sample-euid"
    assert session.added[0].json_addl["properties"]["v0_edge"]["evidence_refs"] == [
        {"euid": "evidence-row"}
    ]


def test_gui_object_mutation_api_rejects_immutable_fields(monkeypatch):
    session = _Session(
        {
            generic_template: [_template()],
            generic_instance: [_instance("persisted-sample-euid", "Sample 1")],
            generic_instance_lineage: [],
            audit_log: [],
        }
    )
    client = _client(monkeypatch, session=session)

    response = client.post(
        "/api/object/persisted-sample-euid/name",
        json={"name": "New", "uid": 999, "template_euid": "persisted-template-euid"},
    )

    assert response.status_code == 400
    assert "Immutable object field(s)" in response.json()["detail"]
    assert "uid" in response.json()["detail"]
    assert "template_euid" in response.json()["detail"]
    assert session.rows[generic_instance][0].name == "Sample 1"


def test_gui_legacy_external_link_writers_are_removed(monkeypatch):
    client = _client(monkeypatch)

    html = client.post(
        "/object/persisted-sample-euid/external-links/new",
        data={"system": "legacy", "foreign_uid": "copied-id"},
    )
    api = client.post(
        "/api/object/persisted-sample-euid/external-links",
        json={"system": "legacy", "foreign_uid": "copied-id"},
    )

    assert html.status_code == 404
    assert api.status_code == 404


def test_gui_exports_are_available_from_web_package():
    from daylily_tapdb.web import create_tapdb_gui_app, create_tapdb_gui_router

    assert callable(create_tapdb_gui_app)
    assert callable(create_tapdb_gui_router)


def test_gui_runtime_surfaces_share_the_sanitized_payload(monkeypatch):
    payload = {
        "format": "tapdb.runtime-info/v1",
        "package": {"version": "9.2.0-test"},
        "python": {},
        "meridian": {},
        "git": {},
        "config": {},
        "database": {},
        "scope": {},
        "storage": {},
        "ui": {},
        "dag": {},
    }
    monkeypatch.setattr(
        "daylily_tapdb.runtime_info.build_runtime_info",
        lambda **_kwargs: payload,
    )
    client = _client(monkeypatch)

    response = client.get("/api/admin/runtime")
    assert response.status_code == 200
    assert response.json() == payload
    page = client.get("/admin/runtime")
    assert page.status_code == 200
    assert "9.2.0-test" in page.text


def test_gui_template_repository_api_and_visible_status(monkeypatch, tmp_path):
    pack = tmp_path / "repository-templates.json"
    inventory = {
        "format": "tapdb.repository-template-inventory/v1",
        "status": "ok",
        "items": [{"stored_euid": "persisted-template-euid", "status": "backed-up"}],
        "counts": {"pending": 0, "backed-up": 1, "failed": 0},
    }
    monkeypatch.setattr(
        "daylily_tapdb.gui.router.repository_inventory",
        lambda *_args, **_kwargs: inventory,
    )
    monkeypatch.setattr(
        "daylily_tapdb.gui.router.export_repository_pack",
        lambda *_args, **kwargs: {
            "format": "tapdb.repository-template-receipt/v1",
            "repository_pack": str(kwargs.get("pack_path") or pack),
        },
    )
    client = _client(monkeypatch)

    response = client.get(
        "/api/templates/repository/status",
        params={"repository_pack": str(pack)},
    )
    assert response.status_code == 200
    assert response.json() == inventory
    page = client.get("/templates", params={"repository_pack": str(pack)})
    assert page.status_code == 200
    assert "backed-up" in page.text
    exported = client.post(
        "/api/templates/repository/export",
        json={"repository_pack": str(pack)},
    )
    assert exported.status_code == 200
    assert exported.json()["format"] == "tapdb.repository-template-receipt/v1"


def test_repository_import_reports_a_scoped_template_write_denial(
    monkeypatch, tmp_path
):
    from daylily_tapdb.templates.runtime import TemplatePermissionError

    def denied(*args, **kwargs):
        raise TemplatePermissionError("Global template creation denied")

    monkeypatch.setattr("daylily_tapdb.gui.router.import_repository_pack", denied)
    response = _client(monkeypatch).post(
        "/api/templates/repository/import",
        json={"repository_pack": str(tmp_path / "templates.json"), "apply": True},
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "Global template creation denied"


def test_gui_extra_and_package_data_contracts_are_declared():
    pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))

    optional = pyproject["project"]["optional-dependencies"]
    assert set(optional["gui"]) >= {"fastapi", "jinja2"}

    package_data = set(pyproject["tool"]["setuptools"]["package-data"]["daylily_tapdb"])
    assert "gui/static/css/*.css" in package_data
    assert "gui/static/js/*.js" in package_data
    assert "gui/templates/*.html" in package_data


def test_retired_form_posts_cannot_mutate_records(monkeypatch):
    session = _Session(
        {
            generic_instance: [],
            generic_template: [],
            generic_instance_lineage: [],
            audit_log: [],
        }
    )
    client = _client(monkeypatch, session=session)
    for endpoint in ("name", "status", "lineage", "edit-json", "repairs"):
        response = client.post(f"/object/unit-row/{endpoint}", data={"apply": "true"})
        assert response.status_code in {404, 405}
    assert not session.added


def test_host_bridge_rejects_foreign_or_inactive_actor_before_opening_a_session(
    monkeypatch,
):
    _patch_gui_app_startup(monkeypatch)
    tenant = "00000000-0000-0000-0000-000000000001"
    additional = "00000000-0000-0000-0000-000000000002"
    identity = {"username": "host-account", "role": "admin"}
    cfg = {
        "tenant_id": tenant,
        "additional_tenant_ids": [additional],
        "client_id": "fixture",
    }
    monkeypatch.setattr("daylily_tapdb.gui.router.get_db_config", lambda **kw: cfg)
    opened = []

    def open_session(path):
        opened.append(path)
        raise AssertionError("A rejected request must not open a session")

    monkeypatch.setattr("daylily_tapdb.gui.router.get_db", open_session)
    bridge = TapdbHostBridge(
        auth_mode="host_session", resolve_user=lambda request: identity
    )
    app = create_tapdb_gui_app(config_path="/fixture.yaml", host_bridge=bridge)
    with TestClient(app, base_url="https://localhost") as client:
        for value in (False, "false", 0):
            identity["is_active"] = value
            response = client.get("/api/search")
            assert response.status_code == 403
            assert response.json()["detail"] == "tapdb_gui_inactive_user"
        identity["is_active"] = True
        for value in ("", "invalid", "00000000-0000-0000-0000-000000000003"):
            identity["tenant_id"] = value
            response = client.get("/api/search")
            assert response.status_code == 403
            assert response.json()["detail"] == "tapdb_gui_tenant_denied"
        for allowed in (tenant, additional):
            identity.update(tenant_id=allowed, require_password_change=True)
            response = client.get("/api/search")
            assert response.status_code == 403
            assert response.json()["detail"] == "tapdb_gui_password_change_required"
    assert not opened


@pytest.mark.parametrize(
    "settings,expected",
    [
        ({"production_like": True, "auth_mode": "disabled"}, "disabled auth"),
        (
            {"target_name": "prod-west", "auth_mode": "shared_host"},
            "shared_host.session_secret",
        ),
        ({"target_name": "west-prod", "auth_mode": "tapdb"}, "admin.session.secret"),
        (
            {"target_name": "production", "auth_mode": "tapdb", "session_secret": " "},
            "admin.session.secret",
        ),
    ],
)
def test_gui_production_startup_rejects_unusable_auth_scope(
    monkeypatch, settings, expected
):
    from daylily_tapdb.gui import router

    monkeypatch.setattr(router, "get_admin_settings", lambda **kwargs: settings)
    with pytest.raises(RuntimeError, match=expected):
        create_tapdb_gui_app(config_path="/fixture.yaml")


def test_gui_dag_mount_failure_stops_startup(monkeypatch):
    from daylily_tapdb.gui import router

    _patch_gui_app_startup(monkeypatch)
    monkeypatch.setattr(
        router,
        "mount_tapdb_dag_surfaces",
        lambda *args, **kwargs: SimpleNamespace(
            mounted=False, diagnostic="invalid owner"
        ),
    )
    with pytest.raises(RuntimeError, match="DAG v2 mount failed: invalid owner"):
        create_tapdb_gui_app(config_path="/fixture.yaml")


def test_gui_origin_rejection_precedes_auth_and_owned_resources_stop_on_shutdown(
    monkeypatch,
):
    from daylily_tapdb.gui import router

    _patch_gui_app_startup(monkeypatch)
    stopped = []
    for callback in (
        "stop_all_writers",
        "dispose_all_engines",
        "dispose_all_runtime_engines",
    ):
        monkeypatch.setattr(
            router, callback, lambda name=callback: stopped.append(name)
        )
    app = create_tapdb_gui_app(config_path="/fixture.yaml")
    with TestClient(app, base_url="https://localhost") as client:
        response = client.get(
            "/api/search", headers={"origin": "https://untrusted.invalid"}
        )
        assert response.status_code == 403
        assert response.text == "Origin not allowed"
    assert stopped == [
        "stop_all_writers",
        "dispose_all_engines",
        "dispose_all_runtime_engines",
    ]
