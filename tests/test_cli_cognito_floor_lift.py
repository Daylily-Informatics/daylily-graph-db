"""Cognito CLI coverage for the explicit-target TapDB contract."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from typer.testing import CliRunner

import daylily_tapdb.cli.cognito as cognito_mod
from daylily_tapdb.cli import app
from daylily_tapdb.cli.context import clear_cli_context, set_cli_context
from daylily_tapdb.cli.db import Environment

runner = CliRunner()


class _FakeConn:
    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def session_scope(self, commit: bool = False):
        _ = commit

        class _Scope:
            def __enter__(self):
                return object()

            def __exit__(self, exc_type, exc, tb):
                return False

        return _Scope()


def _write_config(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    domain_registry = path.parent / "domain_code_registry.json"
    prefix_registry = path.parent / "prefix_ownership_registry.json"
    domain_registry.write_text(
        '{"version":"0.4.0","domains":{"Z":{"name":"test"}}}\n',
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
    auth_file = path.parent / "native-auth.yaml"
    auth_file.write_text(
        yaml.safe_dump(
            {
                "COGNITO_USER_POOL_ID": "pool-1",
                "COGNITO_APP_CLIENT_ID": "client-1",
                "COGNITO_CLIENT_NAME": "tapdb",
                "COGNITO_REGION": "us-west-2",
                "AWS_PROFILE": "fixture-profile",
                "COGNITO_CALLBACK_URL": "https://localhost:8911/auth/callback",
                "COGNITO_LOGOUT_URL": "https://localhost:8911/",
            }
        ),
        encoding="utf-8",
    )
    path.write_text(
        "meta:\n"
        "  config_version: 4\n"
        "  issuance_profile: {version: 1, mode: canonical}\n"
        "  client_id: testclient\n"
        "  database_name: testdb\n"
        "  owner_repo_name: daylily-tapdb\n"
        f"  domain_registry_path: {domain_registry}\n"
        f"  prefix_ownership_registry_path: {prefix_registry}\n"
        "target:\n"
        "  engine_type: local\n"
        "  host: localhost\n"
        "  port: '5533'\n"
        "  ui_port: '8911'\n"
        "  domain_code: Z\n"
        "  user: tapdb\n"
        "  password: filepw\n"
        "  database: tapdb_shared\n"
        "  schema_name: tapdb_testdb\n"
        f"  cognito_auth_config_path: {auth_file}\n"
        "  cognito_user_pool_id: ''\n"
        "safety:\n"
        "  safety_tier: shared\n"
        "  destructive_operations: confirm_required\n",
        encoding="utf-8",
    )
    os.chmod(path, 0o600)
    return path


@pytest.fixture(autouse=True)
def _explicit_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg_path = _write_config(tmp_path / "tapdb-config.yaml")
    clear_cli_context()
    set_cli_context(config_path=cfg_path)
    yield cfg_path
    clear_cli_context()


def test_resolve_expected_ui_port_uses_target_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert cognito_mod._resolve_expected_ui_port() == (8911, "config target.ui_port")

    monkeypatch.setattr(cognito_mod, "get_db_config", lambda: {"ui_port": ""})
    with pytest.raises(RuntimeError, match="target.ui_port is required"):
        cognito_mod._resolve_expected_ui_port()


def test_validate_bound_cognito_uris_uses_explicit_target_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cognito_mod,
        "_resolve_expected_ui_port",
        lambda: (8911, "config target.ui_port"),
    )

    expected_port, source, errors, notices = cognito_mod._validate_bound_cognito_uris(
        {
            "COGNITO_CALLBACK_URL": "https://localhost:8911/auth/callback",
            "COGNITO_LOGOUT_URL": "https://localhost:9443/",
        }
    )

    assert expected_port == 8911
    assert source == "config target.ui_port"
    assert any("port 9443" in msg for msg in errors)
    assert notices == ["COGNITO_CALLBACK_URL: https://localhost:8911/auth/callback"]


def test_write_auth_binding_to_explicit_target_config(_explicit_target: Path) -> None:
    values = cognito_mod._load_daycog_config()
    written = cognito_mod._write_auth_binding_to_tapdb_config(values)
    assert written == _explicit_target
    root = yaml.safe_load(written.read_text(encoding="utf-8"))
    assert root["meta"]["config_version"] == 4
    for key in (
        "COGNITO_USER_POOL_ID",
        "COGNITO_APP_CLIENT_ID",
        "COGNITO_CLIENT_NAME",
        "COGNITO_REGION",
        "COGNITO_CALLBACK_URL",
        "COGNITO_LOGOUT_URL",
    ):
        assert root["target"][key.lower()] == values[key]
    assert "environments" not in root
    assert written.stat().st_mode & 0o777 == 0o600


def test_build_daycog_setup_args_uses_required_callback_shape() -> None:
    args = cognito_mod._build_daycog_setup_args(
        command="setup",
        selected_pool_name="tapdb-users",
        region="us-west-2",
        domain_prefix="tapdb-login",
        attach_domain=True,
        port=8911,
        callback_path="auth/callback",
        oauth_flows="code",
        scopes="openid,email,profile",
        idps="COGNITO,Google",
        password_min_length=12,
        mfa="optional",
        profile="fixture-profile",
        client_name="tapdb",
        callback_url=None,
        logout_url=None,
        autoprovision=True,
        generate_secret=False,
        require_uppercase=True,
        require_lowercase=True,
        require_numbers=True,
        require_symbols=False,
        tags="owner=tapdb",
    )

    assert args[:2] == ["setup", "--name"]
    assert "--callback-url" in args
    assert "https://localhost:8911/auth/callback" in args
    assert "--client-name" in args
    assert "tapdb" in args
    assert "--attach-domain" in args
    assert "--no-require-symbols" in args


def test_pool_command_context_can_run_before_binding() -> None:
    selected_pool, proc_env, region, profile = (
        cognito_mod._resolve_pool_command_context(
            Environment.target,
            region="us-west-2",
            profile="fixture-profile",
        )
    )

    assert selected_pool == ""
    assert proc_env is None
    assert region == "us-west-2"
    assert profile == "fixture-profile"


def test_ensure_actor_user_row_passes_schema_to_connection(
    monkeypatch: pytest.MonkeyPatch,
    attributed_write,
) -> None:
    created: dict[str, object] = {}

    def _fake_create_or_get(session, **kwargs):
        _ = session
        created.update(kwargs)
        return SimpleNamespace(is_active=True), True

    def fake_conn(**kwargs):
        assert kwargs["schema_name"] == "tapdb_testdb"
        assert kwargs["app_username"] == attributed_write.actor_subject
        assert kwargs["attribution"] is attributed_write
        assert kwargs["issuance_profile"]["version"] == 1
        return _FakeConn(**kwargs)

    monkeypatch.setattr(cognito_mod, "TAPDBConnection", fake_conn)
    monkeypatch.setattr(cognito_mod, "create_or_get", _fake_create_or_get)

    cognito_mod._ensure_actor_user_row(
        Environment.target,
        attribution=attributed_write,
        email="Alice@Example.com",
        role="admin",
        display_name="Alice",
    )

    assert created["email"] == "alice@example.com"
    assert created["role"] == "admin"

    with pytest.raises(RuntimeError, match="invalid role"):
        cognito_mod._ensure_actor_user_row(
            Environment.target, attribution=attributed_write, email="a@b.com", role="x"
        )


def test_cognito_bind_cli_has_no_env_positional(tmp_path: Path) -> None:
    cfg_path = _write_config(tmp_path / "tapdb-config.yaml")

    ok = runner.invoke(
        app,
        [
            "--config",
            str(cfg_path),
            "cognito",
            "bind",
            "--pool-id",
            "pool-1",
            "--client-id",
            "client-1",
        ],
    )
    assert ok.exit_code == 0, ok.output

    legacy = runner.invoke(app, ["--config", str(cfg_path), "cognito", "status", "dev"])
    assert legacy.exit_code == 2
    assert "unexpected extra argument" in legacy.output.lower()


def test_cognito_management_commands_delegate_to_daycog_without_env(
    monkeypatch: pytest.MonkeyPatch,
    _explicit_target: Path,
) -> None:
    calls: list[tuple[list[str], object]] = []

    def _fake_daycog(args, env=None):
        calls.append((args, env))
        return "ok"

    monkeypatch.setattr(cognito_mod, "_run_daycog", _fake_daycog)

    result = runner.invoke(
        app,
        [
            "--config",
            str(_explicit_target),
            "cognito",
            "list-apps",
            "--pool-name",
            "pool",
            "--region",
            "us-west-2",
            "--profile",
            "fixture-profile",
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls
    args, proc_env = calls[0]
    assert args == [
        "list-apps",
        "--pool-name",
        "pool",
        "--region",
        "us-west-2",
        "--profile",
        "fixture-profile",
    ]
    assert proc_env is None
