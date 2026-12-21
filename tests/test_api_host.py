"""Management operations remain available to an authenticated headless host."""

from __future__ import annotations

import subprocess
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from daylily_tapdb.web import (
    create_tapdb_api_router,
    management,
    saved_query_principal,
)


def test_api_host_can_be_loaded_without_the_gui_stack():
    # Import in a separate interpreter to avoid GUI fixtures already in sys.modules.
    script = """
import sys
for name in (
    'admin.auth', 'daylily_tapdb.gui', 'daylily_auth_cognito',
    'passlib', 'itsdangerous', 'uvicorn', 'jinja2',
):
    sys.modules[name] = None
from daylily_tapdb.web import create_tapdb_api_router, saved_query_principal
from fastapi import FastAPI
app = FastAPI()
app.include_router(create_tapdb_api_router(
    config_path='/test/explicit.yaml', require_user=lambda: None,
    require_admin=lambda: False,
))
paths = app.openapi()['paths']
assert '/api/saved-queries' in paths
assert '/api/integrity/read/{operation}' in paths
assert '/api/admin/backups' in paths
assert all(path.startswith('/api/') for path in paths)
"""
    subprocess.run([sys.executable, "-c", script], check=True)


@pytest.fixture
def host(monkeypatch):
    cfg = {"tenant_id": str(uuid4()), "client_id": "api-host"}
    actor = {
        "username": "operator",
        "actor_kind": "service",
        "actor_issuer": "owning-service",
        "actor_subject": "operator-account",
        "role": "user",
        "is_active": True,
        "tenant_id": cfg["tenant_id"],
    }
    decisions = {"admin": False}
    authorized = []

    def load_target(*, config_path):
        assert config_path.endswith("/explicit.yaml")
        return cfg

    def require_user(request: Request):
        if request.headers.get("Authorization") != "Bearer test-credential":
            raise HTTPException(401, "host_credential_required")
        return actor

    extension = APIRouter()

    @extension.get("/api/extension")
    def read(request: Request):
        authorized.append(request.state.user)
        return {"actor": request.state.user["actor_subject"]}

    monkeypatch.setattr(management, "get_db_config", load_target)
    app = FastAPI()
    app.include_router(
        create_tapdb_api_router(
            config_path="/test/explicit.yaml",
            require_user=require_user,
            require_admin=lambda: decisions["admin"],
            additional_routers=(extension,),
        )
    )
    with TestClient(app) as client:
        yield SimpleNamespace(
            cfg=cfg,
            actor=actor,
            decisions=decisions,
            client=client,
            authorized=authorized,
            headers={"Authorization": "Bearer test-credential"},
        )


@pytest.mark.parametrize(
    "path",
    [
        "/api/extension",
        "/api/saved-query-executors",
        "/api/admin/overview",
        "/api/admin/readiness",
        "/api/templates",
    ],
)
def test_host_credential_required_before_any_operation(host, path):
    result = host.client.get(path, follow_redirects=False)
    assert result.status_code == 401
    assert result.json() == {"detail": "host_credential_required"}
    assert not host.authorized


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({"actor_issuer": None}, 401),
        ({"actor_subject": " "}, 401),
        ({"actor_kind": "unknown"}, 401),
        ({"role": "owner"}, 403),
        ({"is_active": "true"}, 403),
        ({"require_password_change": True}, 403),
        ({"tenant_id": None}, 403),
        ({"tenant_id": "unknown"}, 403),
    ],
)
def test_host_actor_failures_are_terminal_for_extensions(host, changes, status):
    host.actor.update(changes)
    response = host.client.get("/api/extension", headers=host.headers)
    assert response.status_code == status
    assert not host.authorized


def test_role_scope_is_not_narrowed_by_selecting_one_allowed_tenant(host):
    additional = str(uuid4())
    host.cfg.update(additional_tenant_ids=[additional], allow_global_claims=True)

    def read():
        return host.client.get("/api/extension", headers=host.headers)

    assert read().status_code == 403
    host.actor.update(tenant_id=additional, allow_global_claims=True)
    assert read().status_code == 403
    host.actor.update(
        tenant_id=host.cfg["tenant_id"], additional_tenant_ids=[additional]
    )
    assert read().json() == {"actor": host.actor["actor_subject"]}
    (verified,) = host.authorized
    assert verified["authentication_source"] == "host"


def test_admin_decision_cannot_replace_or_elevate_the_verified_actor(host):
    def validate():
        return host.client.post(
            "/api/templates/validate", json={}, headers=host.headers
        )

    host.decisions["admin"] = True
    assert validate().status_code == 403
    host.actor["role"] = "admin"
    host.decisions["admin"] = False
    assert validate().status_code == 403
    host.decisions["admin"] = {**host.actor, "actor_subject": "someone-else"}
    assert validate().status_code == 403
    host.decisions["admin"] = dict(host.actor)
    result = validate()
    assert result.status_code == 200
    assert result.json()["valid"] is False


def test_saved_query_principal_uses_authenticated_actor_and_exact_tenant(host):
    conn = SimpleNamespace(_bundle=SimpleNamespace(cfg=host.cfg))
    user = {**host.actor, "authentication_source": "host"}
    principal = saved_query_principal(user, conn)
    assert principal.tenant_id == UUID(user["tenant_id"])
    assert principal.actor_subject == user["actor_subject"]
    assert conn.attribution.actor_issuer == user["actor_issuer"]
    assert conn.attribution.service_identity == host.cfg["client_id"]
    with pytest.raises(PermissionError):
        saved_query_principal({**user, "tenant_id": None}, conn)
    with pytest.raises(PermissionError):
        saved_query_principal({**user, "tenant_id": str(uuid4())}, conn)


def test_http_and_embedded_clients_receive_the_same_service_result(host, monkeypatch):
    from daylily_tapdb.gui import create_tapdb_gui_router
    from daylily_tapdb.web import TapdbHostBridge

    host.actor["role"] = "admin"
    host.decisions["admin"] = True
    writes = []

    @contextmanager
    def session_scope(*, commit):
        assert commit is True
        yield object()

    @contextmanager
    def acquire(_path):
        conn = SimpleNamespace(
            _bundle=SimpleNamespace(cfg=host.cfg), session_scope=session_scope
        )
        yield conn
        writes.append(conn.attribution.actor_subject)

    def update(session, selector, changes, *, actor, dry_run, expected_revision):
        assert changes == {"name": "corrected"}
        assert expected_revision == 4 and not dry_run
        return {"record_revision": 5, "actor": actor}

    monkeypatch.setattr(management, "get_db", acquire)
    monkeypatch.setattr(management, "update_object", update)
    gui = FastAPI()
    gui.include_router(
        create_tapdb_gui_router(
            config_path="/test/explicit.yaml",
            host_bridge=TapdbHostBridge(
                auth_mode="host_session", resolve_user=lambda _request: host.actor
            ),
        )
    )
    payload = {"changes": {"name": "corrected"}, "apply": True, "expected_revision": 4}
    path = "/api/objects/persisted-record"
    standalone = host.client.patch(path, json=payload, headers=host.headers)
    with TestClient(gui) as browser:
        embedded = browser.patch(path, json=payload)
    assert standalone.status_code == embedded.status_code == 200
    assert (
        standalone.json()
        == embedded.json()
        == {
            "record_revision": 5,
            "actor": host.actor["username"],
        }
    )
    assert writes == [host.actor["actor_subject"]] * 2


@pytest.mark.parametrize(
    ("missing", "status"),
    [
        ("tenant_id", 401),
        ("actor_kind", 401),
        ("username", 401),
        ("role", 403),
        ("is_active", 403),
    ],
)
def test_bridge_and_api_require_the_same_verified_fields(host, missing, status):
    from daylily_tapdb.gui import create_tapdb_gui_router
    from daylily_tapdb.web import TapdbHostBridge

    # An omitted tenant must also be rejected on a root binding.
    host.cfg["tenant_id"] = None
    host.actor.update(tenant_id=None, email="display@example.org")
    del host.actor[missing]
    browser = FastAPI()
    browser.include_router(
        create_tapdb_gui_router(
            config_path="/test/explicit.yaml",
            host_bridge=TapdbHostBridge(
                auth_mode="host_session", resolve_user=lambda request: host.actor
            ),
        ),
        prefix="/console",
    )
    path = "/api/saved-query-executors"
    with TestClient(browser) as gui:
        response = gui.get("/console" + path, follow_redirects=False)
    assert response.status_code == status
    assert host.client.get(path, headers=host.headers).status_code == status


def test_direct_router_preserves_nested_prefix_in_links_and_denials(host):
    from daylily_tapdb.gui import create_tapdb_gui_router
    from daylily_tapdb.web import TapdbHostBridge

    host.actor["username"] = "CaseSensitive"
    identity = host.actor
    app = FastAPI()
    app.include_router(
        create_tapdb_gui_router(
            config_path="/test/explicit.yaml",
            host_bridge=TapdbHostBridge(
                auth_mode="host_session", resolve_user=lambda request: identity
            ),
        ),
        prefix="/console",
    )
    outer = FastAPI()
    outer.mount("/owner", app)
    with TestClient(outer, follow_redirects=False) as client:
        page = client.get("/owner/console/search")
        assert page.status_code == 200
        assert "CaseSensitive" in page.text
        assert 'href="/owner/console/graph"' in page.text
        assert 'data-api="/owner/console/api/search"' in page.text
        assert 'window.TAPDB_BASE_PATH = "/owner/console"' in page.text
        identity = None
        response = client.get("/owner/console/api/saved-query-executors")
        assert response.status_code == 401
        assert response.json() == {"detail": "host_session_required"}
        assert client.get("/owner/console/search").status_code == 302


def test_rotating_binding_is_visible_on_the_next_request_only(monkeypatch):
    from daylily_tapdb.cli import db_config
    from daylily_tapdb.web import runtime

    target = "/test/explicit.yaml"
    tenant = str(uuid4())
    replacement = str(uuid4())
    settings = {
        "tenant_id": tenant,
        "additional_tenant_ids": [],
        "config_path": target,
        "schema_name": "explicit",
    }
    identity = {
        "username": "Importer",
        "actor_kind": "service",
        "actor_issuer": "host",
        "actor_subject": "importer-account",
        "role": "user",
        "is_active": True,
        "tenant_id": tenant,
    }
    monkeypatch.setattr(db_config, "_resolve_target", lambda **kwargs: dict(settings))
    monkeypatch.setattr(runtime, "_bundles", {})
    monkeypatch.setattr(runtime, "_build_engine_for_cfg", lambda *a, **kw: object())
    extra = APIRouter()

    @extra.get("/api/binding")
    def binding():
        settings["tenant_id"] = replacement
        # A caller editing a returned mapping cannot mutate the authorized binding.
        db_config.get_db_config()["additional_tenant_ids"].append(replacement)
        with runtime.get_db(target) as conn:
            assert conn._bundle.cfg["additional_tenant_ids"] == []
            return {"tenant": conn._bundle.cfg["tenant_id"]}

    app = FastAPI()
    app.include_router(
        create_tapdb_api_router(
            config_path=target,
            require_user=lambda: identity,
            require_admin=lambda: False,
            additional_routers=(extra,),
        )
    )
    with TestClient(app) as client:
        assert client.get("/api/binding").json() == {"tenant": tenant}
        assert client.get("/api/binding").status_code == 403
    assert db_config.get_db_config(config_path=target)["tenant_id"] == replacement


def test_template_version_error_is_a_distinct_management_conflict(host, monkeypatch):
    from daylily_tapdb.factory import TemplateVersionError

    host.actor["role"] = "admin"
    host.decisions["admin"] = True

    @contextmanager
    def session_scope(*, commit):
        yield object()

    @contextmanager
    def acquire(_path):
        yield SimpleNamespace(
            _bundle=SimpleNamespace(cfg=host.cfg), session_scope=session_scope
        )

    def blocked(*args, **kwargs):
        raise TemplateVersionError("template revision is unavailable")

    monkeypatch.setattr(management, "get_db", acquire)
    monkeypatch.setattr(management, "_create_instance_from_template", blocked)
    response = host.client.post(
        "/api/create/selected-template",
        headers=host.headers,
        json={"name": "item", "properties": {}, "create_children": False},
    )
    assert response.status_code == 409
    assert response.headers["X-TapDB-Error"] == "template_version"
    assert response.json() == {"detail": "template revision is unavailable"}
