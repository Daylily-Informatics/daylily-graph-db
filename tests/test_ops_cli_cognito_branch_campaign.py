"""Behavior coverage for explicit native Cognito configuration and operator writes."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import typer
import yaml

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
        domain_prefix=None,
        attach_domain=True,
        port=8911,
        callback_path="/auth/callback",
        callback_url=None,
        logout_url=None,
        autoprovision=True,
        generate_secret=False,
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


def test_daycog_subprocess_success_failure_and_printing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    selected = tmp_path / "auth.yaml"
    monkeypatch.setattr(cognito, "_daycog_config_path", lambda: selected)
    calls: list[list[str]] = []

    def _run(cmd, **_kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout=" output \n", stderr="")

    monkeypatch.setattr(cognito.subprocess, "run", _run)
    assert cognito._run_daycog(["status"], env={"A": "B"}) == "output"
    assert calls == [["daycog", "--config", str(selected), "status"]]
    cognito._run_daycog_printing(["status"])

    monkeypatch.setattr(
        cognito.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(returncode=3, stdout="", stderr="bad"),
    )
    with pytest.raises(RuntimeError, match="bad"):
        cognito._run_daycog(["status"])
    monkeypatch.setattr(
        cognito.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(returncode=4, stdout="", stderr=""),
    )
    with pytest.raises(RuntimeError, match=r"daycog failed \(4\)"):
        cognito._run_daycog(["status"])
    monkeypatch.setattr(cognito, "_run_daycog", lambda *_a, **_k: "")
    cognito._run_daycog_printing(["quiet"])


def test_build_setup_args_all_false_options() -> None:
    args = cognito._build_daycog_setup_args(
        command="setup",
        selected_pool_name="pool",
        region="us-west-2",
        domain_prefix=None,
        attach_domain=False,
        port=8911,
        callback_path="callback",
        oauth_flows="code",
        scopes="openid",
        idps="COGNITO",
        password_min_length=8,
        mfa="off",
        profile=None,
        client_name=None,
        callback_url="https://remote/callback",
        logout_url="https://remote/logout",
        autoprovision=False,
        generate_secret=False,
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
    assert "--profile" not in args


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
    pool, path, loaded, env = cognito._resolve_bound_daycog_config(Environment.target)
    assert (pool, path, loaded) == ("pool-id", selected, values)
    assert env is not cognito.os.environ
    assert cognito._resolve_pool_command_context(
        Environment.target, pool_name="explicit"
    ) == ("explicit", None, "us-west-2", "profile")
    assert cognito._resolve_pool_command_context(
        Environment.target, pool_name="explicit", region="other"
    ) == ("explicit", None, "other", "profile")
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
def test_setup_input_validation(command: str, monkeypatch: pytest.MonkeyPatch) -> None:
    function = (
        cognito.cognito_setup
        if command == "setup"
        else cognito.cognito_setup_with_google
    )
    monkeypatch.setattr(cognito, "get_db_config", lambda: {"ui_port": "8911"})
    kwargs = _setup_kwargs(region=None)
    if command == "setup-with-google":
        kwargs.update(
            google_client_id=None,
            google_client_secret=None,
            google_client_json=None,
            google_scopes="",
        )
    with pytest.raises(RuntimeError, match="region"):
        function(**kwargs)

    kwargs.update(region="r", port=9000)
    with pytest.raises(typer.Exit):
        function(**kwargs)

    kwargs.update(port=None, client_name="wrong")
    with pytest.raises(typer.Exit):
        function(**kwargs)


def test_setup_success_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    finalized: list[dict[str, str]] = []
    monkeypatch.setattr(cognito, "get_db_config", lambda: {"ui_port": "8911"})
    monkeypatch.setattr(
        cognito, "_run_daycog", lambda args, **_k: calls.append(args) or ""
    )
    monkeypatch.setattr(
        cognito, "_finalize_setup_binding", lambda **kwargs: finalized.append(kwargs)
    )
    cognito.cognito_setup(**_setup_kwargs(client_name=None, port=None))
    assert calls[-1][0] == "setup"
    assert calls[-1][1:3] == ["--name", "pool"]
    assert finalized[-1] == {"selected_client_name": "tapdb", "region": "us-west-2"}

    google = _setup_kwargs(
        pool_name="pool",
        client_name=None,
        google_client_id="gid",
        google_client_secret="secret",
        google_client_json="client.json",
        google_scopes="openid",
    )
    cognito.cognito_setup_with_google(**google)
    assert calls[-1][0] == "setup-with-google"
    assert calls[-1][-8:] == [
        "--google-client-id",
        "gid",
        "--google-client-secret",
        "secret",
        "--google-client-json",
        "client.json",
        "--google-scopes",
        "openid",
    ]

    google.update(
        pool_name="pool",
        client_name="tapdb",
        port=8911,
        google_client_id=None,
        google_client_secret=None,
        google_client_json=None,
        google_scopes="",
    )
    cognito.cognito_setup_with_google(**google)
    assert "--google-scopes" not in calls[-1]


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


def test_pool_and_app_commands_render_all_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], object]] = []
    monkeypatch.setattr(
        cognito,
        "_resolve_pool_command_context",
        lambda *_a, **_k: ("pool", {"BOUND": "1"}, "region", "profile"),
    )
    monkeypatch.setattr(
        cognito,
        "_run_daycog_printing",
        lambda args, env=None: calls.append((args, env)),
    )
    cognito.cognito_list_pools(profile="profile", region="region")
    cognito.cognito_list_apps(pool_name="pool", profile="profile", region="region")
    cognito.cognito_add_app(
        app_name="app",
        callback_url="https://callback",
        pool_name="pool",
        profile="profile",
        region="region",
        logout_url="https://logout",
        generate_secret=True,
        oauth_flows="code",
        scopes="openid",
        idps="COGNITO",
        read_attributes="email,name",
        set_default=True,
    )
    cognito.cognito_edit_app(
        app_name="app",
        client_id="client",
        new_app_name="new",
        callback_url="https://callback",
        logout_url="https://logout",
        oauth_flows="code",
        scopes="openid",
        idps="COGNITO",
        set_default=True,
        pool_name="pool",
        profile="profile",
        region="region",
    )
    cognito.cognito_remove_app(
        app_name="app",
        client_id="client",
        pool_name="pool",
        profile="profile",
        region="region",
        force=True,
        delete_config=False,
    )
    cognito.cognito_add_google_idp(
        app_name="app",
        client_id="client",
        pool_name="pool",
        profile="profile",
        region="region",
        google_client_id="gid",
        google_client_secret="secret",
        google_client_json="json",
        scopes="openid",
    )
    assert len(calls) == 6
    assert "--generate-secret" in calls[2][0]
    assert "--read-attributes" in calls[2][0]
    assert "--new-app-name" in calls[3][0]
    assert "--keep-config" in calls[4][0]
    assert "--google-client-secret" in calls[5][0]


def test_app_commands_minimal_and_selector_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        cognito,
        "_resolve_pool_command_context",
        lambda *_a, **_k: ("pool", None, "region", "configured-profile"),
    )
    monkeypatch.setattr(
        cognito, "_run_daycog_printing", lambda args, env=None: calls.append(args)
    )
    cognito.cognito_list_pools(profile=None, region="region")
    cognito.cognito_list_apps(pool_name="pool", profile=None, region="region")
    cognito.cognito_add_app(
        app_name="app",
        callback_url="url",
        pool_name="pool",
        profile=None,
        region="region",
        logout_url=None,
        generate_secret=False,
        oauth_flows="code",
        scopes="openid",
        idps="COGNITO",
        read_attributes=None,
        set_default=False,
    )
    cognito.cognito_edit_app(
        app_name="app",
        client_id=None,
        new_app_name=None,
        callback_url=None,
        logout_url=None,
        oauth_flows=None,
        scopes=None,
        idps=None,
        set_default=False,
        pool_name="pool",
        profile=None,
        region="region",
    )
    cognito.cognito_remove_app(
        app_name=None,
        client_id="client",
        pool_name="pool",
        profile=None,
        region="region",
        force=False,
        delete_config=True,
    )
    cognito.cognito_add_google_idp(
        app_name=None,
        client_id="client",
        pool_name="pool",
        profile=None,
        region="region",
        google_client_id=None,
        google_client_secret=None,
        google_client_json=None,
        scopes="openid",
    )
    assert all("configured-profile" in args for args in calls)

    for function, kwargs in [
        (
            cognito.cognito_edit_app,
            dict(
                app_name=None,
                client_id=None,
                new_app_name=None,
                callback_url=None,
                logout_url=None,
                oauth_flows=None,
                scopes=None,
                idps=None,
                set_default=False,
                pool_name="pool",
                profile=None,
                region="r",
            ),
        ),
        (
            cognito.cognito_remove_app,
            dict(
                app_name=None,
                client_id=None,
                pool_name="pool",
                profile=None,
                region="r",
                force=False,
                delete_config=True,
            ),
        ),
        (
            cognito.cognito_add_google_idp,
            dict(
                app_name=None,
                client_id=None,
                pool_name="pool",
                profile=None,
                region="r",
                google_client_id=None,
                google_client_secret=None,
                google_client_json=None,
                scopes="openid",
            ),
        ),
    ]:
        with pytest.raises(typer.Exit):
            function(**kwargs)


def test_config_fix_flow_and_add_user_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attributed_write
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        cognito,
        "_resolve_pool_command_context",
        lambda *_a, **_k: ("pool", {"BOUND": "1"}, "region", "profile"),
    )
    monkeypatch.setattr(
        cognito, "_run_daycog_printing", lambda args, env=None: calls.append(args)
    )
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
        lambda _env: ("pool-id", "ctx", _ctx_values(), {"A": "B"}),
    )
    cognito.cognito_fix_auth_flows()

    with pytest.raises(typer.Exit):
        cognito.cognito_add_user(
            email="user@example.com",
            password="pw",
            role="owner",
            display_name=None,
            no_verify=True,
        )

    monkeypatch.setattr(
        cognito,
        "_resolve_bound_daycog_config",
        lambda _env: (_ for _ in ()).throw(RuntimeError("not bound")),
    )
    with pytest.raises(typer.Exit):
        cognito.cognito_add_user(
            email="user@example.com",
            password="pw",
            role="user",
            display_name=None,
            no_verify=True,
        )

    monkeypatch.setattr(
        cognito,
        "_resolve_bound_daycog_config",
        lambda _env: ("pool-id", "ctx", _ctx_values(), {"A": "B"}),
    )
    daycog_calls: list[list[str]] = []
    monkeypatch.setattr(
        cognito, "_run_daycog", lambda args, env=None: daycog_calls.append(args) or ""
    )

    def ensure_actor(_environment, **kwargs):
        assert kwargs["attribution"] is attributed_write

    monkeypatch.setattr(cognito, "_ensure_actor_user_row", ensure_actor)
    monkeypatch.setattr(cognito, "_daycog_config_path", lambda: tmp_path / "daycog")
    with pytest.raises(typer.BadParameter, match="Email is required"):
        cognito.cognito_add_user(
            email=" ", password="pw", role="user", display_name=None, no_verify=False
        )
    assert not daycog_calls
    cognito.cognito_add_user(
        email=" USER@EXAMPLE.COM ",
        password="pw",
        role="admin",
        display_name="User",
        no_verify=True,
    )
    cognito.cognito_add_user(
        email="user2@example.com",
        password="pw",
        role="user",
        display_name=None,
        no_verify=False,
    )
    assert daycog_calls[0][:2] == ["add-user", "user@example.com"]
    assert "--no-verify" in daycog_calls[0]
    assert "--no-verify" not in daycog_calls[1]

    monkeypatch.setattr(
        cognito,
        "_ensure_actor_user_row",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("db failed")),
    )
    with pytest.raises(typer.Exit):
        cognito.cognito_add_user(
            email="user@example.com",
            password="pw",
            role="user",
            display_name=None,
            no_verify=False,
        )


def test_add_user_requires_authenticated_operator_before_daycog(monkeypatch):
    monkeypatch.setattr(cognito, "invocation_attribution", lambda: None)
    with pytest.raises(typer.BadParameter, match="--attribution"):
        cognito.cognito_add_user(
            email="new@example.com",
            password="pw",
            role="user",
            display_name=None,
            no_verify=False,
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
