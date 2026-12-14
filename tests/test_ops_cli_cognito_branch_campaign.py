"""Behavior coverage for explicit native Cognito configuration and operator writes."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer
import yaml
from typer.testing import CliRunner

import daylily_tapdb.cli.cognito as cognito
from daylily_tapdb.cli.db import Environment


def _ctx_values(**updates: str) -> dict[str, str]:
    values = {
        "COGNITO_USER_POOL_ID": "pool-id",
        "COGNITO_APP_CLIENT_ID": "app-id",
        "COGNITO_REGION": "us-west-2",
        "COGNITO_CLIENT_NAME": "tapdb",
        "AWS_PROFILE": "profile",
    }
    values.update(updates)
    return values


def _setup_kwargs(**updates):
    values = dict(
        pool_name="pool",
        client_name="tapdb",
        profile="profile",
        region="us-west-2",
        domain_prefix="login",
        attach_domain=True,
        callback_url="https://localhost:8911/auth/callback",
        logout_url=None,
        autoprovision=True,
        secret_file=None,
        oauth_flows="code",
        scopes="openid,email",
        idps="COGNITO",
        password_min_length=8,
        require_uppercase=True,
        require_lowercase=True,
        require_numbers=True,
        require_symbols=False,
        mfa="off",
        tags=None,
    )
    values.update(updates)
    return values


@pytest.fixture(autouse=True)
def _outputs(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("error", "warning", "success", "print_text"):
        monkeypatch.setattr(getattr(cognito, "ccyo_out"), name, lambda *_a, **_k: None)


@pytest.mark.parametrize("path", ["", "relative.yaml"])
def test_daycog_requires_explicit_absolute_auth_file(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cognito, "get_db_config", lambda: {"cognito_auth_config_path": path}
    )
    with pytest.raises(RuntimeError, match="explicit absolute"):
        cognito._daycog_config_path()


def test_selected_daycog_file_requires_flat_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    selected = tmp_path / "auth.yaml"
    monkeypatch.setattr(
        cognito, "get_db_config", lambda: {"cognito_auth_config_path": str(selected)}
    )
    with pytest.raises(ValueError, match="not found"):
        cognito._load_daycog_config()
    selected.write_text(yaml.safe_dump({"contexts": {"other": _ctx_values()}}))
    with pytest.raises(ValueError):
        cognito._load_daycog_config()
    selected.write_text(yaml.safe_dump(_ctx_values(COGNITO_APP_CLIENT_ID="")))
    with pytest.raises(ValueError, match="COGNITO_APP_CLIENT_ID"):
        cognito._load_daycog_config()
    selected.write_text(yaml.safe_dump(_ctx_values()))
    assert cognito._load_daycog_config() == _ctx_values()


def test_expected_port_and_uri_validation_variants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for invalid_port in ("invalid", "0", "65536", "-2", "²"):
        monkeypatch.setattr(cognito, "get_db_config", lambda: {"ui_port": invalid_port})
        with pytest.raises(RuntimeError, match="target.ui_port"):
            cognito._resolve_expected_ui_port()
    monkeypatch.setattr(cognito, "_resolve_expected_ui_port", lambda: (8911, "cfg"))
    assert cognito._validate_bound_cognito_uris({}) == (8911, "cfg", [], [])
    for invalid in ("broken", "http://remote.example/logout"):
        _, _, errors, notices = cognito._validate_bound_cognito_uris(
            {
                "COGNITO_CALLBACK_URL": "https://remote.example:8443/callback",
                "COGNITO_LOGOUT_URL": invalid,
            }
        )
        assert len(errors) == 1 and "absolute HTTPS URI" in errors[0]
        assert notices == ["COGNITO_CALLBACK_URL: https://remote.example:8443/callback"]
    for local in ("127.0.0.1", "[::1]"):
        _, _, errors, _ = cognito._validate_bound_cognito_uris(
            {"COGNITO_LOGOUT_URL": f"https://{local}/"}
        )
        assert "port 443" in errors[0]


@pytest.mark.parametrize(
    "authority",
    [
        "example.com:0",
        "example.com:65536",
        "example.com:bad",
        "[::",
        ":8443",
        "a:b@example.com",
    ],
)
def test_invalid_callback_fails_before_binding_and_does_not_echo_credential(
    authority, monkeypatch
):
    monkeypatch.setattr(cognito, "_resolve_expected_ui_port", lambda: (8911, "cfg"))
    with pytest.raises(RuntimeError, match="COGNITO_CALLBACK_URL") as exc:
        cognito._write_auth_binding_to_tapdb_config(
            _ctx_values(COGNITO_CALLBACK_URL=f"https://{authority}/auth/callback")
        )
    assert authority not in str(exc.value)


@pytest.mark.parametrize("root", [None, [], {}, {"target": []}])
def test_write_binding_rejects_invalid_config_shapes(
    root, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "tapdb.yaml"
    target.write_text(yaml.safe_dump(root))
    monkeypatch.setattr(cognito, "get_config_path", lambda: target)
    monkeypatch.setattr(cognito, "get_db_config", lambda: {"ui_port": "8911"})
    with pytest.raises(RuntimeError, match="Invalid explicit TapDB target"):
        cognito._write_auth_binding_to_tapdb_config(_ctx_values())


def test_write_binding_requires_file_and_full_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cognito, "get_config_path", lambda: tmp_path / "absent.yaml")
    monkeypatch.setattr(cognito, "get_db_config", lambda: {"ui_port": "8911"})
    with pytest.raises(FileNotFoundError):
        cognito._write_auth_binding_to_tapdb_config(_ctx_values())
    for key in ("COGNITO_USER_POOL_ID", "COGNITO_APP_CLIENT_ID", "COGNITO_REGION"):
        with pytest.raises(RuntimeError, match=key):
            cognito._write_auth_binding_to_tapdb_config(_ctx_values(**{key: ""}))
    with pytest.raises(RuntimeError, match="port 9123"):
        cognito._write_auth_binding_to_tapdb_config(
            _ctx_values(COGNITO_CALLBACK_URL="https://localhost:9123/auth/callback")
        )


def test_daycog_uses_selected_file_and_preserves_native_prompt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    selected = tmp_path / "native auth.yaml"
    monkeypatch.setattr(cognito, "_daycog_config_path", lambda: selected)
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=0, stdout=" output \n", stderr="")

    monkeypatch.setattr(cognito.subprocess, "run", run)
    assert cognito._run_daycog(["list-pools"]) == "output"
    assert calls[0][0] == [
        sys.executable,
        "-m",
        "daylily_auth_cognito.cli.main",
        "--config",
        str(selected),
        "list-pools",
    ]
    assert calls[0][1]["stdout"] == subprocess.PIPE
    cognito._run_daycog_printing(["remove-app", "--client-id", "selected"])
    assert calls[-1][1]["stdout"] is None
    cognito._run_daycog_printing(["remove-app", "--client-id", "selected", "--force"])
    assert calls[-1][1]["stdout"] == subprocess.PIPE


def test_daycog_failure_retains_exit_status_without_credential_details(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    messages = []
    monkeypatch.setattr(cognito.ccyo_out, "error", messages.append)
    monkeypatch.setattr(cognito, "_daycog_config_path", lambda: tmp_path / "auth.yaml")
    monkeypatch.setattr(
        cognito.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=3, stdout="private output", stderr="private diagnostic"
        ),
    )
    with pytest.raises(typer.Exit) as failed:
        cognito._run_daycog(["auth-config", "create"])
    assert failed.value.exit_code == 3
    assert messages == ["daycog auth-config create failed (exit 3)."]


def test_build_setup_args_all_false_options(monkeypatch) -> None:
    monkeypatch.setattr(cognito, "get_db_config", lambda: {"ui_port": "8911"})
    args = cognito._build_daycog_setup_args(
        command="setup",
        selected_pool_name="pool",
        region="us-west-2",
        domain_prefix=None,
        attach_domain=False,
        oauth_flows="code",
        scopes="openid",
        idps="COGNITO",
        password_min_length=8,
        mfa="off",
        profile="profile",
        client_name="tapdb",
        callback_url="https://remote/callback",
        logout_url="https://remote/logout",
        autoprovision=False,
        secret_file=None,
        require_uppercase=False,
        require_lowercase=False,
        require_numbers=False,
        require_symbols=True,
        tags=None,
    )
    assert "--no-attach-domain" in args
    assert "--no-require-uppercase" in args
    assert "--no-require-lowercase" in args
    assert "--no-require-numbers" in args
    assert "--require-symbols" in args
    assert "--profile" in args
    assert "--autoprovision" not in args


def test_finalize_setup_binding_success_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    values = _ctx_values()
    writes = []
    monkeypatch.setattr(cognito, "_daycog_config_path", lambda: tmp_path / "auth.yaml")
    monkeypatch.setattr(cognito, "_load_daycog_config", lambda: values)
    monkeypatch.setattr(
        cognito,
        "_write_auth_binding_to_tapdb_config",
        lambda binding: writes.append(binding) or tmp_path / "tapdb.yaml",
    )
    with pytest.raises(RuntimeError, match="different Cognito client"):
        cognito._finalize_setup_binding(
            selected_client_name="another", region="us-west-2"
        )
    with pytest.raises(RuntimeError, match="different Cognito region"):
        cognito._finalize_setup_binding(
            selected_client_name="tapdb", region="us-east-1"
        )
    with pytest.raises(RuntimeError, match="--client-id"):
        cognito.cognito_bind(pool_id="pool-id", client_id="wrong")
    with pytest.raises(RuntimeError, match="--pool-id"):
        cognito.cognito_bind(pool_id="other", client_id="app-id")
    assert not writes
    cognito._finalize_setup_binding(selected_client_name="tapdb", region="us-west-2")
    assert writes == [values]


def test_bound_and_pool_context_resolution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    values = _ctx_values()
    selected = tmp_path / "auth.yaml"
    target = {k.lower(): v for k, v in values.items() if k.startswith("COGNITO_")}
    monkeypatch.setattr(cognito, "_daycog_config_path", lambda: selected)
    monkeypatch.setattr(cognito, "get_db_config", lambda: target)
    monkeypatch.setattr(cognito, "_load_daycog_config", lambda: values)
    for key in target:
        original = target[key]
        target[key] = "different"
        with pytest.raises(RuntimeError, match=key):
            cognito._resolve_bound_daycog_config(Environment.target)
        target[key] = original
    pool, path, loaded = cognito._resolve_bound_daycog_config(Environment.target)
    assert (pool, path, loaded) == ("pool-id", selected, values)
    assert cognito._resolve_pool_command_context(
        Environment.target, pool_name="explicit"
    ) == ("explicit", "us-west-2", "profile")
    assert cognito._resolve_pool_command_context(
        Environment.target, pool_name="explicit", region="other"
    ) == ("explicit", "other", "profile")
    for key, option in (("COGNITO_REGION", "--region"), ("AWS_PROFILE", "--profile")):
        with monkeypatch.context() as scoped:
            scoped.delitem(values, key)
            with pytest.raises(RuntimeError, match=option):
                cognito._resolve_pool_command_context(Environment.target)


def test_required_client_and_actor_failures(
    monkeypatch: pytest.MonkeyPatch, attributed_write
) -> None:
    assert (
        cognito._validate_required_client_name(_ctx_values(), context_label="ctx")
        == "tapdb"
    )
    with pytest.raises(RuntimeError, match="must select Cognito app client name"):
        cognito._validate_required_client_name({}, context_label="ctx")
    with pytest.raises(RuntimeError, match="email is required"):
        cognito._ensure_actor_user_row(
            Environment.target, attribution=attributed_write, email=" "
        )

    cfg = {
        "engine_type": "local",
        "iam_auth": "false",
        "region": "r",
        "host": "h",
        "port": "1",
        "hostaddr": "",
        "user": "u",
        "secret_arn": "",
        "database": "d",
        "domain_code": "Z",
        "owner_repo_name": "repo",
        "issuance_profile": {"version": 1, "mode": "canonical"},
        "schema_name": "schema",
        "config_path": "/abs/tapdb-config.yaml",
    }
    monkeypatch.setattr(cognito, "get_db_config", lambda: cfg)

    class _Conn:
        def __init__(self, **kwargs):
            assert kwargs["db_pass"] is None
            assert kwargs["iam_auth"] is False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def session_scope(self, *, commit):
            assert commit is True
            return self

    monkeypatch.setattr(cognito, "TAPDBConnection", _Conn)
    monkeypatch.setattr(
        cognito,
        "create_or_get",
        lambda *_a, **_k: (SimpleNamespace(is_active=False), False),
    )
    with pytest.raises(RuntimeError, match="inactive"):
        cognito._ensure_actor_user_row(
            Environment.target, attribution=attributed_write, email="USER@example.com"
        )
    monkeypatch.setattr(
        cognito,
        "create_or_get",
        lambda *_a, **_k: (SimpleNamespace(is_active=True, role="admin"), False),
    )
    with pytest.raises(RuntimeError, match="has role 'admin', requested 'user'"):
        cognito._ensure_actor_user_row(
            Environment.target, attribution=attributed_write, email="USER@example.com"
        )
    cognito._ensure_actor_user_row(
        Environment.target,
        attribution=attributed_write,
        email="USER@example.com",
        role="admin",
    )


@pytest.mark.parametrize("command", ["setup", "setup-with-google"])
@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"region": " "}, "--region"),
        ({"profile": ""}, "--profile"),
        ({"domain_prefix": None}, "--domain-prefix"),
        ({"client_name": "other"}, "--client-name"),
        ({"callback_url": ""}, "--callback-url"),
        ({"callback_url": "https://localhost:9000/return"}, "port 9000"),
        ({"secret_file": Path("relative")}, "--secret-file"),
    ],
)
def test_invalid_setup_stops_before_provisioning(
    command, changes, reason, tmp_path, monkeypatch
):
    monkeypatch.setattr(cognito, "get_db_config", lambda: {"ui_port": "8911"})
    monkeypatch.setattr(cognito, "_run_daycog", lambda *_: pytest.fail("remote write"))
    kwargs = _setup_kwargs(**changes)
    function = cognito.cognito_setup
    if command == "setup-with-google":
        function = cognito.cognito_setup_with_google
        kwargs.update(
            google_client_json=tmp_path / "web.json",
            attribute_map="email=email",
            google_scopes="openid",
        )
    with pytest.raises(typer.BadParameter, match=reason):
        function(**kwargs)


def test_setup_binds_only_the_registered_callback_and_file_destinations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    finalized = []
    monkeypatch.setattr(cognito, "get_db_config", lambda: {"ui_port": "8911"})
    monkeypatch.setattr(cognito, "_run_daycog", calls.append)
    monkeypatch.setattr(
        cognito, "_finalize_setup_binding", lambda **kw: finalized.append(kw)
    )
    cognito.cognito_setup(**_setup_kwargs())
    assert calls[-1][:3] == ["setup", "--name", "pool"]
    assert "--port" not in calls[-1] and "--callback-path" not in calls[-1]
    assert "--secret-file" not in calls[-1]
    assert finalized[-1] == {"selected_client_name": "tapdb", "region": "us-west-2"}
    secret_file = tmp_path / "client-secret"
    google_client = tmp_path / "web.json"
    cognito.cognito_setup_with_google(
        **_setup_kwargs(
            google_client_json=google_client,
            attribute_map="email=email",
            google_scopes="openid",
            secret_file=secret_file,
        )
    )
    args = calls[-1]
    assert args[0] == "setup-with-google"
    assert args[args.index("--secret-file") + 1] == str(secret_file)
    assert args[-6:] == [
        "--google-client-json",
        str(google_client),
        "--attribute-map",
        "email=email",
        "--google-scopes",
        "openid",
    ]
    assert len(finalized) == 2


def test_status_variants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    values = _ctx_values(COGNITO_CALLBACK_URL="https://localhost:8911/auth/callback")
    target = {k.lower(): v for k, v in values.items()}
    target["ui_port"] = "8911"
    monkeypatch.setattr(cognito, "_daycog_config_path", lambda: tmp_path / "auth.yaml")
    monkeypatch.setattr(cognito, "get_db_config", lambda: target)
    monkeypatch.setattr(cognito, "_load_daycog_config", lambda: values)
    with monkeypatch.context() as scoped:
        scoped.delitem(target, "cognito_user_pool_id")
        with pytest.raises(RuntimeError, match="cognito_user_pool_id"):
            cognito.cognito_status()
    with monkeypatch.context() as scoped:
        scoped.setitem(values, "COGNITO_CLIENT_NAME", "wrong")
        with pytest.raises(RuntimeError, match="client name"):
            cognito.cognito_status()
    with monkeypatch.context() as scoped:
        scoped.setitem(values, "COGNITO_LOGOUT_URL", "https://localhost:9000/")
        with pytest.raises(RuntimeError, match="port 9000"):
            cognito.cognito_status()
    cognito.cognito_status()


def test_app_commands_delegate_public_daycog_options(monkeypatch, tmp_path):
    forwarded = []
    monkeypatch.setattr(cognito, "_run_daycog_printing", forwarded.append)
    pool = ["--pool-name", "selected", "--profile", "profile", "--region", "region"]
    selectors = ["--client-id", "client"]
    app_policy = [
        "--read-attributes",
        "email,name",
        "--explicit-auth-flows",
        "ALLOW_USER_PASSWORD_AUTH",
        "--set-default",
    ]
    google = [
        "--google-client-json",
        str(tmp_path / "web.json"),
        "--attribute-map",
        "email=email",
    ]
    secret = ["--secret-file", str(tmp_path / "client-secret")]
    runner = CliRunner()
    for cmd in (
        ["list-pools", "--profile", "profile", "--region", "region"],
        ["list-apps", *pool],
        [
            "add-app",
            *pool,
            "--app-name",
            "tapdb",
            "--callback-url",
            "https://host/callback",
            "--logout-url",
            "https://host/",
            *secret,
            *app_policy,
        ],
        [
            "edit-app",
            *pool,
            *selectors,
            "--new-app-name",
            "renamed",
            "--callback-url",
            "https://host/callback",
            "--logout-url",
            "https://host/",
            "--oauth-flows",
            "code",
            "--idp",
            "COGNITO",
            "--scopes",
            "openid",
            *app_policy,
        ],
        ["remove-app", *pool, *selectors, "--force"],
        ["add-google-idp", *pool, *selectors, *google],
    ):
        result = runner.invoke(cognito.cognito_app, cmd)
        assert result.exit_code == 0, (result.output, result.exception)
        args = forwarded[-1]
        assert args[0] == cmd[0]
        for i, token in enumerate(cmd[1:], 1):
            if token.startswith("--"):
                assert token in args
                if token not in ("--force", "--set-default"):
                    assert args[args.index(token) + 1] == cmd[i + 1]
    assert "--generate-secret" not in forwarded[2]
    assert "--keep-config" not in forwarded[4]
    assert "--google-client-secret" not in forwarded[5]


@pytest.mark.parametrize("command", ["edit-app", "remove-app", "add-google-idp"])
@pytest.mark.parametrize("selection", [[], ["--app-name", "one", "--client-id", "two"]])
def test_app_commands_require_one_selector(monkeypatch, command, selection, tmp_path):
    monkeypatch.setattr(
        cognito, "_run_daycog", lambda *_: pytest.fail("remote mutation")
    )
    args = [command, "--pool-name", "pool", *selection]
    if command == "add-google-idp":
        args.extend(
            [
                "--google-client-json",
                str(tmp_path / "web.json"),
                "--attribute-map",
                "email=email",
            ]
        )
    result = CliRunner().invoke(cognito.cognito_app, args)
    assert result.exit_code == 2
    assert "exactly one" in result.output


def test_bound_profile_and_minimal_management_options(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(cognito, "_load_daycog_config", lambda: _ctx_values())
    monkeypatch.setattr(cognito, "_run_daycog_printing", calls.append)
    runner = CliRunner()
    for args in (
        ["list-pools"],
        ["list-apps", "--pool-name", "pool"],
        [
            "add-app",
            "--pool-name",
            "pool",
            "--app-name",
            "tapdb",
            "--callback-url",
            "https://host/callback",
        ],
        ["edit-app", "--pool-name", "pool", "--app-name", "tapdb"],
        ["remove-app", "--pool-name", "pool", "--app-name", "tapdb"],
        [
            "add-google-idp",
            "--pool-name",
            "pool",
            "--app-name",
            "tapdb",
            "--google-client-json",
            str(tmp_path / "web.json"),
            "--attribute-map",
            "email=email",
        ],
    ):
        result = runner.invoke(cognito.cognito_app, args)
        assert result.exit_code == 0, (result.output, result.exception)
        assert calls[-1][calls[-1].index("--profile") + 1] == "profile"
        assert calls[-1][calls[-1].index("--region") + 1] == "us-west-2"


def test_config_fix_flow_and_add_user_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attributed_write
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(cognito, "_run_daycog_printing", calls.append)
    cognito.cognito_config_print()
    cognito.cognito_config_create(
        pool_name="pool",
        pool_id=None,
        client_name="tapdb",
        client_id=None,
        profile="profile",
        region="region",
    )
    cognito.cognito_config_update(
        pool_name=None,
        pool_id="pool-id",
        client_name=None,
        client_id="app-id",
        profile="profile",
        region="region",
    )
    assert [args[:2] for args in calls] == [
        ["auth-config", op] for op in ("print", "create", "update")
    ]
    assert calls[1][-4:] == ["--pool-name", "pool", "--client-name", "tapdb"]
    assert calls[2][-4:] == ["--pool-id", "pool-id", "--client-id", "app-id"]

    monkeypatch.setattr(
        cognito,
        "_resolve_bound_daycog_config",
        lambda _env: (_ for _ in ()).throw(RuntimeError("not bound")),
    )
    with pytest.raises(typer.Exit):
        cognito.cognito_fix_auth_flows()
    monkeypatch.setattr(
        cognito,
        "_resolve_bound_daycog_config",
        lambda _env: ("pool-id", "ctx", _ctx_values()),
    )
    cognito.cognito_fix_auth_flows()

    with pytest.raises(typer.Exit):
        cognito.cognito_add_user(
            email="user@example.com",
            password_file=tmp_path / "password",
            role="owner",
            display_name=None,
            email_verified=True,
        )

    monkeypatch.setattr(
        cognito,
        "_resolve_bound_daycog_config",
        lambda _env: (_ for _ in ()).throw(RuntimeError("not bound")),
    )
    with pytest.raises(typer.Exit):
        cognito.cognito_add_user(
            email="user@example.com",
            password_file=tmp_path / "password",
            role="user",
            display_name=None,
            email_verified=True,
        )

    monkeypatch.setattr(
        cognito,
        "_resolve_bound_daycog_config",
        lambda _env: ("pool-id", "ctx", _ctx_values()),
    )
    daycog_calls: list[list[str]] = []
    monkeypatch.setattr(cognito, "_run_daycog", daycog_calls.append)

    def ensure_actor(_environment, **kwargs):
        assert kwargs["attribution"] is attributed_write

    monkeypatch.setattr(cognito, "_ensure_actor_user_row", ensure_actor)
    monkeypatch.setattr(cognito, "_daycog_config_path", lambda: tmp_path / "daycog")
    with pytest.raises(typer.BadParameter, match="Email is required"):
        cognito.cognito_add_user(
            email=" ",
            password_file=tmp_path / "password",
            role="user",
            display_name=None,
            email_verified=False,
        )
    assert not daycog_calls
    cognito.cognito_add_user(
        email=" USER@EXAMPLE.COM ",
        password_file=tmp_path / "password",
        role="admin",
        display_name="User",
        email_verified=True,
    )
    cognito.cognito_add_user(
        email="user2@example.com",
        password_file=tmp_path / "password",
        role="user",
        display_name=None,
        email_verified=False,
    )
    assert daycog_calls[0][:2] == ["add-user", "user@example.com"]
    assert daycog_calls[0][2:] == [
        "--email-verified",
        "--password-file",
        str(tmp_path / "password"),
    ]
    assert daycog_calls[1][2:] == [
        "--email-unverified",
        "--password-file",
        str(tmp_path / "password"),
    ]

    monkeypatch.setattr(
        cognito,
        "_ensure_actor_user_row",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("db failed")),
    )
    with pytest.raises(typer.Exit):
        cognito.cognito_add_user(
            email="user@example.com",
            password_file=tmp_path / "password",
            role="user",
            display_name=None,
            email_verified=False,
        )


@pytest.mark.parametrize(
    "arguments",
    [
        ["add-user", "user@example.org", "--email-unverified"],
        ["add-user", "user@example.org", "--password-file", "/private/password"],
        [
            "add-user",
            "user@example.org",
            "--email-verified",
            "--password-file",
            "relative",
        ],
        ["add-user", "user@example.org", "--password", "unused", "--email-verified"],
        [
            "add-user",
            "user@example.org",
            "--password-file",
            "/private/password",
            "--no-verify",
        ],
        [
            "setup",
            "--pool-name",
            "pool",
            "--region",
            "region",
            "--profile",
            "profile",
            "--no-attach-domain",
        ],
        [
            "add-google-idp",
            "--pool-name",
            "pool",
            "--client-id",
            "selected",
            "--google-client-json",
            "/private/web.json",
        ],
        [
            "add-google-idp",
            "--pool-name",
            "pool",
            "--client-id",
            "selected",
            "--google-client-json",
            "/private/web.json",
            "--attribute-map",
            "  ",
        ],
        [
            "add-google-idp",
            "--pool-name",
            "pool",
            "--client-id",
            "selected",
            "--attribute-map",
            "email=email",
            "--google-client-json",
            "relative",
        ],
        [
            "add-google-idp",
            "--pool-name",
            "pool",
            "--client-id",
            "selected",
            "--attribute-map",
            "email=email",
            "--google-client-secret",
            "unused",
        ],
    ],
)
def test_missing_or_retired_credentials_fail_before_daycog(
    monkeypatch, arguments, attributed_write
):
    monkeypatch.setattr(cognito, "_load_daycog_config", lambda: _ctx_values())
    monkeypatch.setattr(
        cognito,
        "_resolve_bound_daycog_config",
        lambda _env: ("pool-id", "ctx", _ctx_values()),
    )
    monkeypatch.setattr(cognito, "_run_daycog", lambda *_: pytest.fail("remote write"))
    result = CliRunner().invoke(cognito.cognito_app, arguments)
    assert result.exit_code == 2, (result.output, result.exception)


@pytest.mark.parametrize("verification", ["--email-verified", "--email-unverified"])
def test_daycog_user_failure_does_not_provision_actor(
    monkeypatch, tmp_path, attributed_write, verification
):
    password_file = str(tmp_path / "temporary password")
    monkeypatch.setattr(
        cognito,
        "_resolve_bound_daycog_config",
        lambda _env: ("pool-id", "ctx", _ctx_values()),
    )

    def fail_native(args):
        assert args == [
            "add-user",
            "user@example.org",
            verification,
            "--password-file",
            password_file,
        ]
        raise typer.Exit(3)

    monkeypatch.setattr(cognito, "_run_daycog", fail_native)
    monkeypatch.setattr(
        cognito,
        "_ensure_actor_user_row",
        lambda *_a, **_k: pytest.fail("local write after failed remote operation"),
    )
    result = CliRunner().invoke(
        cognito.cognito_app,
        [
            "add-user",
            "USER@example.org",
            verification,
            "--password-file",
            password_file,
        ],
    )
    assert result.exit_code == 3, (result.output, result.exception)


def test_add_user_requires_authenticated_operator_before_daycog(monkeypatch, tmp_path):
    monkeypatch.setattr(cognito, "invocation_attribution", lambda: None)
    with pytest.raises(typer.BadParameter, match="--attribution"):
        cognito.cognito_add_user(
            email="new@example.com",
            password_file=tmp_path / "password",
            role="user",
            display_name=None,
            email_verified=False,
        )


@pytest.mark.parametrize(
    "operation", [cognito.cognito_config_create, cognito.cognito_config_update]
)
@pytest.mark.parametrize(
    ("pool_name", "pool_id", "client_name", "client_id", "message"),
    [
        (None, None, "tapdb", None, "--pool-name"),
        ("pool", "pool-id", "tapdb", None, "--pool-name"),
        ("pool", None, None, None, "--client-name"),
        ("pool", None, "tapdb", "app-id", "--client-name"),
        (" ", None, "tapdb", None, "--pool-name"),
        ("pool", None, None, " ", "--client-name"),
    ],
)
def test_config_commands_require_exact_selectors(
    operation, pool_name, pool_id, client_name, client_id, message
):
    with pytest.raises(RuntimeError, match=message):
        operation(
            pool_name=pool_name,
            pool_id=pool_id,
            client_name=client_name,
            client_id=client_id,
            region="region",
            profile="profile",
        )


@pytest.mark.parametrize("setting", ["profile", "region"])
def test_no_implicit_cloud_context_for_auth_config(monkeypatch, setting):
    values = dict(profile="explicit", region="explicit")
    values[setting] = " "
    with pytest.raises(RuntimeError, match="--profile and --region"):
        cognito.cognito_config_create(
            pool_name="pool",
            pool_id=None,
            client_name="tapdb",
            client_id=None,
            **values,
        )
    with pytest.raises(RuntimeError, match=f"--{setting}"):
        cognito._resolve_pool_command_context(Environment.target, **values)
