"""Tests for TAPDB Admin Cognito runtime resolution."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi import Request

from admin.cognito import resolve_tapdb_pool_config
from daylily_tapdb.cli.context import clear_cli_context, set_cli_context


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, 0o600)


def _config_path(tmp_path: Path) -> Path:
    return tmp_path / ".config" / "tapdb" / "local" / "tapdb" / "tapdb-config.yaml"


def _write_test_registries(tmp_path: Path) -> tuple[Path, Path]:
    domain_registry = tmp_path / "domain_code_registry.json"
    prefix_registry = tmp_path / "prefix_ownership_registry.json"
    domain_registry.write_text(
        '{"version":"0.4.0","domains":{"Z":{"name":"test-localhost"}}}\n',
        encoding="utf-8",
    )
    prefix_registry.write_text(
        (
            '{"version":"0.4.0","ownership":{"Z":{'
            '"TPX":{"issuer_app_code":"daylily-tapdb"},'
            '"EDG":{"issuer_app_code":"daylily-tapdb"},'
            '"ADT":{"issuer_app_code":"daylily-tapdb"},'
            '"SYS":{"issuer_app_code":"daylily-tapdb"},'
            '"MSG":{"issuer_app_code":"daylily-tapdb"}}}}\n'
        ),
        encoding="utf-8",
    )
    return domain_registry, prefix_registry


def _write_config(tmp_path: Path, target_extra: str = "") -> Path:
    cfg_path = _config_path(tmp_path)
    domain_registry, prefix_registry = _write_test_registries(tmp_path)
    _write(
        cfg_path,
        "meta:\n"
        "  config_version: 4\n"
        "  issuance_profile: {version: 1, mode: canonical}\n"
        "  client_id: local\n"
        "  database_name: tapdb\n"
        "  owner_repo_name: daylily-tapdb\n"
        f"  domain_registry_path: {domain_registry}\n"
        f"  prefix_ownership_registry_path: {prefix_registry}\n"
        "target:\n"
        "  engine_type: local\n"
        "  host: localhost\n"
        "  port: 5432\n"
        "  ui_port: 8911\n"
        "  domain_code: Z\n"
        "  user: test\n"
        "  database: tapdb_shared\n"
        "  schema_name: tapdb_tapdb\n"
        f"{target_extra}"
        "safety:\n"
        "  safety_tier: shared\n"
        "  destructive_operations: confirm_required\n",
    )
    return cfg_path


@pytest.fixture(autouse=True)
def _clear_cli_context_fixture() -> None:
    clear_cli_context()
    yield
    clear_cli_context()


def test_resolve_tapdb_pool_config_from_tapdb_yaml(tmp_path: Path):
    cfg_path = _write_config(
        tmp_path,
        "  cognito_user_pool_id: us-east-1_TESTPOOL\n"
        "  cognito_app_client_id: client123\n"
        "  cognito_client_name: tapdb\n"
        "  cognito_region: us-east-1\n"
        "  cognito_domain: tapdb-users.auth.us-east-1.amazoncognito.com\n"
        "  cognito_callback_url: https://localhost:8911/auth/callback\n"
        "  cognito_logout_url: https://localhost:8911/login\n"
        "  aws_profile: test-profile\n",
    )

    set_cli_context(config_path=cfg_path)
    cfg = resolve_tapdb_pool_config()
    assert cfg.pool_id == "us-east-1_TESTPOOL"
    assert cfg.app_client_id == "client123"
    assert cfg.region == "us-east-1"
    assert cfg.aws_profile == "test-profile"
    assert cfg.source_file == cfg_path


def test_resolve_tapdb_pool_config_requires_pool_id(tmp_path: Path):
    cfg_path = _write_config(tmp_path)

    set_cli_context(config_path=cfg_path)
    with pytest.raises(RuntimeError, match="cognito_user_pool_id"):
        resolve_tapdb_pool_config()


def test_resolve_tapdb_pool_config_requires_client_id(tmp_path: Path):
    cfg_path = _write_config(
        tmp_path,
        "  cognito_user_pool_id: us-east-1_TESTPOOL\n"
        "  cognito_client_name: tapdb\n"
        "  cognito_region: us-east-1\n",
    )

    set_cli_context(config_path=cfg_path)
    with pytest.raises(RuntimeError, match="cognito_app_client_id"):
        resolve_tapdb_pool_config()


def test_resolve_tapdb_pool_config_requires_tapdb_client_name(tmp_path: Path):
    cfg_path = _write_config(
        tmp_path,
        "  cognito_user_pool_id: us-east-1_TESTPOOL\n"
        "  cognito_app_client_id: client123\n"
        "  cognito_client_name: wrong-client\n"
        "  cognito_region: us-east-1\n",
    )

    set_cli_context(config_path=cfg_path)
    with pytest.raises(RuntimeError, match="cognito_client_name"):
        resolve_tapdb_pool_config()


def test_mounted_guis_resolve_auth_for_their_own_target_during_concurrent_requests(
    tmp_path, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient

    from admin import auth
    from daylily_tapdb.cli.context import active_config_path
    from daylily_tapdb.gui import router

    selected = tmp_path / "caller.yaml"
    set_cli_context(config_path=selected)
    rendezvous = Barrier(2)

    def make_app(label):
        directory = tmp_path / label
        directory.mkdir()
        path = _write_config(
            directory,
            f"  cognito_user_pool_id: {label}\n"
            f"  cognito_app_client_id: client-{label}\n"
            "  cognito_client_name: tapdb\n"
            "  cognito_region: us-east-1\n",
        )
        app = router.create_tapdb_gui_app(config_path=str(path))

        @app.get("/active-pool")
        def active_pool():
            rendezvous.wait(timeout=5)
            return resolve_tapdb_pool_config().pool_id

        return app, path

    first, first_path = make_app("first")
    second, _ = make_app("second")
    assert active_config_path() == selected
    with (
        TestClient(first, base_url="https://localhost") as left,
        TestClient(second, base_url="https://localhost") as right,
        ThreadPoolExecutor(max_workers=2) as workers,
    ):

        def read_pool(client):
            return client.get("/active-pool").json()

        assert list(workers.map(read_pool, [left, right])) == ["first", "second"]

    async def resolve_account(_request):
        return {"username": resolve_tapdb_pool_config().pool_id}

    monkeypatch.setattr(auth, "get_current_user", resolve_account)
    direct = router.create_tapdb_gui_router(config_path=str(first_path))

    @direct.get("/active-actor")
    def active_actor(user=Depends(router.require_tapdb_gui_user)):
        return user["username"]

    host = FastAPI()
    host.include_router(direct)
    with TestClient(host) as client:
        assert client.get("/active-actor").json() == "first"
    assert active_config_path() == selected


def test_request_config_restores_parent_after_failure_and_isolates_explicit_cli(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from cli_core_yo import runtime

    from daylily_tapdb.cli.context import active_config_path, request_config_path
    from daylily_tapdb.cli.spec import spec

    caller = tmp_path / "cli.yaml"
    request = tmp_path / "ui.yaml"
    nested = tmp_path / "nested.yaml"
    selected = tmp_path / "explicit.yaml"
    set_cli_context(config_path=caller)
    with request_config_path(request):
        with pytest.raises(RuntimeError, match="request failed"):
            with request_config_path(nested):
                assert active_config_path() == nested
                raise RuntimeError("request failed")
        assert active_config_path() == request
        with monkeypatch.context() as scoped:
            command = SimpleNamespace(spec=SimpleNamespace(prog_name="uvicorn"))
            scoped.setattr(runtime, "get_context", lambda: command)
            assert active_config_path() == request
            command.spec = spec
            command.settings = runtime.service_settings(spec)
            assert active_config_path() is None
            command.settings = runtime.service_settings(spec, config=selected)
            assert active_config_path() == selected
        assert active_config_path() == request
    assert active_config_path() == caller


def test_native_signed_cookie_requires_same_target_before_resolving_local_uid(
    tmp_path, monkeypatch
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.middleware.sessions import SessionMiddleware

    from admin import auth
    from daylily_tapdb.gui import auth_routes

    cfg = _write_config(tmp_path, "  cognito_user_pool_id: first\n")
    set_cli_context(config_path=cfg)
    monkeypatch.setattr(auth_routes, "update_last_login", lambda uid: None)
    monkeypatch.setattr(auth, "_auth_disabled", lambda: False)
    monkeypatch.setattr(auth, "_shared_auth_enabled", lambda: False)
    lookups = []

    def resolve(uid):
        lookups.append(uid)
        return {"uid": uid, "username": "current"}

    monkeypatch.setattr(auth, "get_user_by_uid", resolve)
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="same-fixture-signing-key")

    @app.post("/login")
    async def issue(request: Request, bound: bool = True):
        if bound:
            auth_routes._start_authenticated_session(
                request, {"uid": 54}, "current", "token"
            )
        else:
            request.session.update(user_uid=54, cognito_access_token="old")
        request.session["host_setting"] = "retained"

    @app.get("/who")
    async def who(request: Request):
        user = await auth.get_current_user(request)
        return {"user": user, "keys": sorted(request.session)}

    with TestClient(app) as client:
        client.post("/login?bound=false")
        denied = {"user": None, "keys": ["host_setting"]}
        assert client.get("/who").json() == denied
        assert not lookups
        client.post("/login")
        assert client.get("/who").json()["user"]["uid"] == 54
        _write_config(tmp_path, "  cognito_user_pool_id: second\n")
        assert client.get("/who").json() == denied
        client.post("/login")
        _write_config(
            tmp_path,
            "  cognito_user_pool_id: second\n  tenant_id: 00000000-0000-0000-0000-000000000003\n",
        )
        assert client.get("/who").json() == denied
        assert lookups == [54]


def test_native_cookie_audience_tracks_endpoint_identity_not_credential_refresh(
    tmp_path, monkeypatch
):
    from admin import auth
    from daylily_tapdb.cli import db_config

    cfg = db_config.get_db_config(config_path=_write_config(tmp_path))
    monkeypatch.setattr(db_config, "get_db_config", lambda: cfg)
    original = auth.native_session_target()
    cfg.update(password="rotated", cognito_app_client_secret="also-rotated")
    assert auth.native_session_target() == original
    for field, value in (
        ("unix_socket_dir", "/var/run/local"),
        ("hostaddr", "127.0.0.1"),
        ("server_port", "15433"),
        ("region", "us-east-1"),
        ("aws_profile", "another-account"),
        ("cluster_identifier", "second-cluster"),
        ("owner_repo_name", "another-owner"),
        ("issuance_profile", {"version": 1, "mode": "single_prefix", "prefix": "SA"}),
    ):
        with monkeypatch.context() as changed:
            changed.setitem(cfg, field, value)
            assert auth.native_session_target() != original
