"""TAPDB Cognito integration commands.

Operational lifecycle is delegated to the daylily-auth-cognito CLI (`daycog`).
TAPDB binds one explicitly selected flat auth-config file and its pool/client identities.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import typer
import yaml
from cli_core_yo import ccyo_out

from daylily_tapdb import TAPDBConnection
from daylily_tapdb.cli.db import Environment
from daylily_tapdb.cli.db_config import get_config_path, get_db_config
from daylily_tapdb.security_context import Attribution, invocation_attribution
from daylily_tapdb.user_store import create_or_get

cognito_app = typer.Typer(help="Cognito auth integration commands (via daycog)")
config_app = typer.Typer(help="Explicit daycog flat auth-config utilities")
cognito_app.add_typer(config_app, name="config")
REQUIRED_COGNITO_CLIENT_NAME = "tapdb"


def _daycog_config_path() -> Path:
    """Use the selected current-format auth file; never infer a home context."""
    cfg = get_db_config()
    raw = str(cfg.get("cognito_auth_config_path") or "").strip()
    if not raw or not Path(raw).is_absolute():
        raise RuntimeError(
            "target.cognito_auth_config_path must name an explicit absolute "
            "daycog flat auth-config file. Set it with "
            "tapdb db-config update --cognito-auth-config-path."
        )
    return Path(raw)


def _load_daycog_config() -> dict[str, str]:
    from daylily_auth_cognito.cli.config import load_config_file

    return load_config_file(_daycog_config_path(), require_required_keys=True)


def _validate_required_client_name(
    values: dict[str, str], *, context_label: str
) -> str:
    actual = str(values.get("COGNITO_CLIENT_NAME") or "").strip()
    if actual != REQUIRED_COGNITO_CLIENT_NAME:
        raise RuntimeError(
            f"{context_label} must select Cognito app client name "
            f"{REQUIRED_COGNITO_CLIENT_NAME!r} (got {actual!r})."
        )
    return actual


def _resolve_expected_ui_port() -> tuple[int, str]:
    cfg = get_db_config()
    raw = str(cfg.get("ui_port") or "").strip()
    if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= 65535:
        raise RuntimeError(
            "target.ui_port is required for Cognito callbacks and must be 1 to 65535"
        )
    return int(raw), "config target.ui_port"


def _validate_bound_cognito_uris(
    values: dict[str, str],
) -> tuple[int, str, list[str], list[str]]:
    expected_port, source = _resolve_expected_ui_port()
    errors: list[str] = []
    notices: list[str] = []
    for key in ("COGNITO_CALLBACK_URL", "COGNITO_LOGOUT_URL"):
        uri = str(values.get(key) or "").strip()
        if not uri:
            continue
        try:
            parsed = urlparse(uri)
            port = parsed.port if parsed.port is not None else 443
        except ValueError:
            errors.append(f"{key}: invalid host or port in HTTPS URI")
            continue
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or not port
        ):
            errors.append(f"{key}: must be an absolute HTTPS URI without credentials")
            continue
        if (
            parsed.hostname in {"localhost", "127.0.0.1", "::1"}
            and port != expected_port
        ):
            errors.append(
                f"{key}: port {port} does not match target.ui_port {expected_port}"
            )
            continue
        notices.append(f"{key}: {uri}")
    return expected_port, source, errors, notices


def _write_auth_binding_to_tapdb_config(values: dict[str, str]) -> Path:
    """Bind the native selected file's pool/client identities to the GUI target."""
    _validate_required_client_name(values, context_label="selected daycog auth config")
    for key in ("COGNITO_USER_POOL_ID", "COGNITO_APP_CLIENT_ID", "COGNITO_REGION"):
        if not str(values.get(key) or "").strip():
            raise RuntimeError(f"Selected auth config is missing {key}")
    _, _, errors, _ = _validate_bound_cognito_uris(values)
    if errors:
        raise RuntimeError("; ".join(errors))
    config_path = get_config_path()
    existing = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(existing, dict) or not isinstance(existing.get("target"), dict):
        raise RuntimeError(f"Invalid explicit TapDB target config: {config_path}")
    target = existing["target"]
    for key in (
        "COGNITO_USER_POOL_ID",
        "COGNITO_APP_CLIENT_ID",
        "COGNITO_CLIENT_NAME",
        "COGNITO_REGION",
        "COGNITO_DOMAIN",
        "COGNITO_CALLBACK_URL",
        "COGNITO_LOGOUT_URL",
    ):
        target[key.lower()] = str(values.get(key) or "")
    config_path.write_text(yaml.safe_dump(existing, sort_keys=False), encoding="utf-8")
    os.chmod(config_path, stat.S_IRUSR | stat.S_IWUSR)
    return config_path


def _run_daycog(args: list[str]) -> str:
    """Run the installed CLI in TapDB's interpreter against the selected file."""
    cmd = [
        sys.executable,
        "-m",
        "daylily_auth_cognito.cli.main",
        "--config",
        str(_daycog_config_path()),
        *args,
    ]
    # Only the native remove prompt must own the terminal while it is running.
    interactive = args[0] == "remove-app" and "--force" not in args
    result = subprocess.run(
        cmd,
        stdout=None if interactive else subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode:
        # Provider diagnostics and command arguments can contain credentials.
        operation = " ".join(args[:2]) if args[0] == "auth-config" else args[0]
        ccyo_out.error(f"daycog {operation} failed (exit {result.returncode}).")
        raise typer.Exit(result.returncode)
    return (result.stdout or "").strip()


def _run_daycog_printing(args: list[str]) -> None:
    out = _run_daycog(args)
    if out:
        ccyo_out.print_text(out)


def _credential_path(path: Path, flag: str) -> str:
    """Do not resolve credential paths against the caller's working directory."""
    if not path.is_absolute():
        raise typer.BadParameter(f"{flag} requires an absolute path")
    return str(path)


def _app_selector(app_name: Optional[str], client_id: Optional[str]) -> list[str]:
    if bool(app_name) == bool(client_id) or not (app_name or client_id or "").strip():
        raise typer.BadParameter("Select exactly one of --app-name or --client-id")
    if app_name:
        return ["--app-name", app_name]
    return ["--client-id", client_id]


def _google_options(google_client_json: Path, attribute_map: str) -> list[str]:
    if not attribute_map.strip():
        raise typer.BadParameter("--attribute-map requires Cognito=Google pairs")
    return [
        "--google-client-json",
        _credential_path(google_client_json, "--google-client-json"),
        "--attribute-map",
        attribute_map,
    ]


def _build_daycog_setup_args(
    *,
    command: str,
    selected_pool_name: str,
    region: str,
    domain_prefix: Optional[str],
    attach_domain: bool,
    oauth_flows: str,
    scopes: str,
    idps: str,
    password_min_length: int,
    mfa: str,
    profile: str,
    client_name: str,
    callback_url: str,
    logout_url: Optional[str],
    autoprovision: bool,
    secret_file: Optional[Path],
    require_uppercase: bool,
    require_lowercase: bool,
    require_numbers: bool,
    require_symbols: bool,
    tags: Optional[str],
) -> list[str]:
    if not region.strip() or not profile.strip():
        raise typer.BadParameter(
            "--region and --profile are required for Cognito setup"
        )
    if client_name != REQUIRED_COGNITO_CLIENT_NAME:
        raise typer.BadParameter("TapDB requires --client-name tapdb")
    if attach_domain and not (domain_prefix and domain_prefix.strip()):
        raise typer.BadParameter("Supply --domain-prefix or choose --no-attach-domain")
    if not callback_url.strip():
        raise typer.BadParameter("Supply a registered --callback-url")
    _, _, errors, _ = _validate_bound_cognito_uris(
        {"COGNITO_CALLBACK_URL": callback_url, "COGNITO_LOGOUT_URL": logout_url or ""}
    )
    if errors:
        raise typer.BadParameter(" ".join(errors))
    args = [
        command,
        "--name",
        selected_pool_name,
        "--client-name",
        client_name,
        "--profile",
        profile,
        "--region",
        region,
        "--callback-url",
        callback_url,
        "--oauth-flows",
        oauth_flows,
        "--scopes",
        scopes,
        "--idp",
        idps,
        "--password-min-length",
        str(password_min_length),
        "--mfa",
        mfa,
        "--attach-domain" if attach_domain else "--no-attach-domain",
    ]
    if domain_prefix:
        args.extend(["--domain-prefix", domain_prefix])
    if logout_url is not None:
        args.extend(["--logout-url", logout_url])
    if autoprovision:
        args.append("--autoprovision")
    if secret_file is not None:
        args.extend(["--secret-file", _credential_path(secret_file, "--secret-file")])
    for rule, required in (
        ("uppercase", require_uppercase),
        ("lowercase", require_lowercase),
        ("numbers", require_numbers),
        ("symbols", require_symbols),
    ):
        args.append(f"--require-{rule}" if required else f"--no-require-{rule}")
    if tags:
        args.extend(["--tags", tags])
    return args


def _finalize_setup_binding(*, selected_client_name: str, region: str) -> None:
    values = _load_daycog_config()
    if values.get("COGNITO_CLIENT_NAME") != selected_client_name:
        raise RuntimeError("Native setup result selects a different Cognito client")
    if values.get("COGNITO_REGION") != region:
        raise RuntimeError("Native setup result selects a different Cognito region")
    cfg_path = _write_auth_binding_to_tapdb_config(values)
    ccyo_out.success(
        f"Bound native Cognito auth config to explicit TapDB target: {cfg_path}"
    )
    ccyo_out.print_text(f"Auth config: {_daycog_config_path()}")


def _resolve_bound_daycog_config(
    env: Environment,
) -> tuple[str, Path, dict[str, str]]:
    _ = env
    cfg = get_db_config()
    values = _load_daycog_config()
    _validate_required_client_name(values, context_label="selected daycog auth config")
    for key in (
        "cognito_user_pool_id",
        "cognito_app_client_id",
        "cognito_client_name",
        "cognito_region",
    ):
        configured = str(cfg.get(key) or "").strip()
        if not configured or configured != str(values.get(key.upper()) or "").strip():
            raise RuntimeError(
                f"TapDB target.{key} must match the selected daycog auth config; use cognito bind"
            )
    return (
        values["COGNITO_USER_POOL_ID"],
        _daycog_config_path(),
        values,
    )


def _resolve_pool_command_context(
    env: Environment,
    *,
    pool_name: Optional[str] = None,
    region: Optional[str] = None,
    profile: Optional[str] = None,
) -> tuple[str, str, str]:
    _ = env
    values = _load_daycog_config() if region is None or profile is None else {}
    selected_region = region if region is not None else values.get("COGNITO_REGION")
    selected_profile = profile if profile is not None else values.get("AWS_PROFILE")
    if not selected_region or not selected_region.strip():
        raise RuntimeError(
            "Explicit --region or selected auth-config COGNITO_REGION is required"
        )
    if not selected_profile or not selected_profile.strip():
        raise RuntimeError(
            "Explicit --profile or selected auth-config AWS_PROFILE is required"
        )
    return pool_name or "", selected_region, selected_profile


def _ensure_actor_user_row(
    env: Environment,
    *,
    attribution: Attribution,
    email: str,
    role: str = "user",
    display_name: Optional[str] = None,
) -> None:
    """Ensure TAPDB has an actor-backed user row for the Cognito identity."""
    normalized_email = (email or "").strip().lower()
    if not normalized_email:
        raise RuntimeError("email is required for TAPDB actor user creation")
    if role not in ("admin", "user"):
        raise RuntimeError(f"invalid role: {role}")
    _ = env
    cfg = get_db_config()
    engine_type = str(cfg["engine_type"]).strip().lower()
    iam_auth = str(cfg["iam_auth"]).strip().lower() in (
        "true",
        "1",
        "yes",
        "on",
    )
    region = str(cfg["region"]).strip()

    from daylily_tapdb.performance import runtime_options

    with TAPDBConnection(
        **runtime_options(cfg),
        db_hostname=f"{cfg['host']}:{cfg['port']}",
        db_hostaddr=cfg.get("hostaddr") or None,
        db_user=cfg["user"],
        db_pass=cfg.get("password") if "password" in cfg else None,
        secret_arn=cfg.get("secret_arn") or None,
        db_name=cfg["database"],
        engine_type=engine_type,
        region=region,
        iam_auth=iam_auth,
        app_username=attribution.actor_subject,
        attribution=attribution,
        domain_code=str(cfg["domain_code"]),
        owner_repo_name=str(cfg["owner_repo_name"]),
        issuance_profile=cfg["issuance_profile"],
        schema_name=str(cfg["schema_name"]),
        tenant_id=str(cfg.get("tenant_id") or "") or None,
        additional_tenant_ids=tuple(cfg.get("additional_tenant_ids", ())),
        allow_global_rows=bool(cfg.get("allow_global_claims")),
        config_identity=str(cfg["config_path"]),
        aws_profile=str(cfg.get("aws_profile") or "") or None,
        sslrootcert=str(cfg.get("sslrootcert") or "") or None,
        server_port=int(cfg["server_port"]) if cfg.get("server_port") else None,
    ) as conn:
        with conn.session_scope(commit=True) as session:
            user, created = create_or_get(
                session,
                login_identifier=normalized_email,
                email=normalized_email,
                display_name=display_name,
                role=role,
                is_active=True,
                require_password_change=False,
                password_hash=None,
                cognito_username=normalized_email,
            )
    if not user.is_active:
        raise RuntimeError(f"TAPDB user {normalized_email} is inactive")
    if not created and user.role != role:
        raise RuntimeError(
            f"Existing TAPDB user {normalized_email} has role {user.role!r}, "
            f"requested {role!r}. Existing permissions were preserved."
        )


@cognito_app.command("setup")
def cognito_setup(
    pool_name: str = typer.Option(
        ..., "--pool-name", "-n", help="Explicit Cognito pool name"
    ),
    client_name: str = typer.Option(
        REQUIRED_COGNITO_CLIENT_NAME, "--client-name", help="TapDB app client name"
    ),
    profile: str = typer.Option(..., "--profile", help="Explicit AWS profile"),
    region: str = typer.Option(..., "--region", "-r", help="Explicit AWS region"),
    domain_prefix: Optional[str] = typer.Option(
        None,
        "--domain-prefix",
        help="Explicit prefix when attaching a hosted domain",
    ),
    attach_domain: bool = typer.Option(
        True,
        "--attach-domain/--no-attach-domain",
        help="Attach/ensure Cognito Hosted UI domain",
    ),
    callback_url: str = typer.Option(
        ..., "--callback-url", help="Full registered HTTPS callback URL"
    ),
    logout_url: Optional[str] = typer.Option(
        None, "--logout-url", help="Optional logout URL for app client"
    ),
    autoprovision: bool = typer.Option(
        True,
        "--autoprovision/--no-autoprovision",
        help="Reuse existing app client by --client-name (default: enabled)",
    ),
    secret_file: Optional[Path] = typer.Option(
        None, "--secret-file", help="New absolute file for a confidential client secret"
    ),
    oauth_flows: str = typer.Option(
        "code", "--oauth-flows", help="Comma-separated OAuth flows"
    ),
    scopes: str = typer.Option(
        "openid,email,profile", "--scopes", help="Comma-separated OAuth scopes"
    ),
    idps: str = typer.Option(
        "COGNITO", "--idp", help="Comma-separated identity providers"
    ),
    password_min_length: int = typer.Option(
        8, "--password-min-length", help="Minimum password length"
    ),
    require_uppercase: bool = typer.Option(
        True,
        "--require-uppercase/--no-require-uppercase",
        help="Require uppercase characters in passwords",
    ),
    require_lowercase: bool = typer.Option(
        True,
        "--require-lowercase/--no-require-lowercase",
        help="Require lowercase characters in passwords",
    ),
    require_numbers: bool = typer.Option(
        True,
        "--require-numbers/--no-require-numbers",
        help="Require numbers in passwords",
    ),
    require_symbols: bool = typer.Option(
        False,
        "--require-symbols/--no-require-symbols",
        help="Require symbols in passwords",
    ),
    mfa: str = typer.Option("off", "--mfa", help="MFA mode: off|optional|required"),
    tags: Optional[str] = typer.Option(
        None, "--tags", help="Comma-separated tags in key=value format"
    ),
) -> None:
    """Create/reuse Cognito pool via daycog and bind pool ID into tapdb config."""
    args = _build_daycog_setup_args(
        command="setup",
        selected_pool_name=pool_name,
        region=region,
        domain_prefix=domain_prefix,
        attach_domain=attach_domain,
        oauth_flows=oauth_flows,
        scopes=scopes,
        idps=idps,
        password_min_length=password_min_length,
        mfa=mfa,
        profile=profile,
        client_name=client_name,
        callback_url=callback_url,
        logout_url=logout_url,
        autoprovision=autoprovision,
        secret_file=secret_file,
        require_uppercase=require_uppercase,
        require_lowercase=require_lowercase,
        require_numbers=require_numbers,
        require_symbols=require_symbols,
        tags=tags,
    )

    _run_daycog(args)
    _finalize_setup_binding(
        selected_client_name=client_name,
        region=region,
    )


@cognito_app.command("setup-with-google")
def cognito_setup_with_google(
    pool_name: str = typer.Option(
        ..., "--pool-name", "-n", help="Explicit Cognito pool name"
    ),
    client_name: str = typer.Option(
        REQUIRED_COGNITO_CLIENT_NAME, "--client-name", help="TapDB app client name"
    ),
    profile: str = typer.Option(..., "--profile", help="Explicit AWS profile"),
    region: str = typer.Option(..., "--region", "-r", help="Explicit AWS region"),
    domain_prefix: Optional[str] = typer.Option(
        None,
        "--domain-prefix",
        help="Explicit prefix when attaching a hosted domain",
    ),
    attach_domain: bool = typer.Option(
        True,
        "--attach-domain/--no-attach-domain",
        help="Attach/ensure Cognito Hosted UI domain",
    ),
    callback_url: str = typer.Option(
        ..., "--callback-url", help="Full registered HTTPS callback URL"
    ),
    logout_url: Optional[str] = typer.Option(
        None, "--logout-url", help="Optional logout URL for app client"
    ),
    autoprovision: bool = typer.Option(
        True,
        "--autoprovision/--no-autoprovision",
        help="Reuse existing app client by --client-name (default: enabled)",
    ),
    secret_file: Optional[Path] = typer.Option(
        None, "--secret-file", help="New absolute file for a confidential client secret"
    ),
    oauth_flows: str = typer.Option(
        "code", "--oauth-flows", help="Comma-separated OAuth flows"
    ),
    scopes: str = typer.Option(
        "openid,email,profile", "--scopes", help="Comma-separated OAuth scopes"
    ),
    idps: str = typer.Option(
        "COGNITO", "--idp", help="Comma-separated identity providers"
    ),
    password_min_length: int = typer.Option(
        8, "--password-min-length", help="Minimum password length"
    ),
    require_uppercase: bool = typer.Option(
        True,
        "--require-uppercase/--no-require-uppercase",
        help="Require uppercase characters in passwords",
    ),
    require_lowercase: bool = typer.Option(
        True,
        "--require-lowercase/--no-require-lowercase",
        help="Require lowercase characters in passwords",
    ),
    require_numbers: bool = typer.Option(
        True,
        "--require-numbers/--no-require-numbers",
        help="Require numbers in passwords",
    ),
    require_symbols: bool = typer.Option(
        False,
        "--require-symbols/--no-require-symbols",
        help="Require symbols in passwords",
    ),
    mfa: str = typer.Option("off", "--mfa", help="MFA mode: off|optional|required"),
    tags: Optional[str] = typer.Option(
        None, "--tags", help="Comma-separated tags in key=value format"
    ),
    google_client_json: Path = typer.Option(
        ...,
        "--google-client-json",
        help="Absolute path to private Google web client JSON",
    ),
    attribute_map: str = typer.Option(
        ..., "--attribute-map", help="Comma-separated Cognito=Google claim pairs"
    ),
    google_scopes: str = typer.Option(
        "openid email profile", "--google-scopes", help="Google authorize scopes"
    ),
) -> None:
    """Create/reuse Cognito pool+app and configure Google IdP; bind pool ID."""
    args = _build_daycog_setup_args(
        command="setup-with-google",
        selected_pool_name=pool_name,
        region=region,
        domain_prefix=domain_prefix,
        attach_domain=attach_domain,
        oauth_flows=oauth_flows,
        scopes=scopes,
        idps=idps,
        password_min_length=password_min_length,
        mfa=mfa,
        profile=profile,
        client_name=client_name,
        callback_url=callback_url,
        logout_url=logout_url,
        autoprovision=autoprovision,
        secret_file=secret_file,
        require_uppercase=require_uppercase,
        require_lowercase=require_lowercase,
        require_numbers=require_numbers,
        require_symbols=require_symbols,
        tags=tags,
    )
    args.extend(_google_options(google_client_json, attribute_map))
    if google_scopes:
        args.extend(["--google-scopes", google_scopes])

    _run_daycog(args)
    _finalize_setup_binding(
        selected_client_name=client_name,
        region=region,
    )


@cognito_app.command("bind")
def cognito_bind(
    pool_id: str = typer.Option(
        ..., "--pool-id", help="Exact selected Cognito pool ID"
    ),
    client_id: str = typer.Option(
        ..., "--client-id", help="Exact selected Cognito app client ID"
    ),
) -> None:
    """Bind the selected native flat auth config to the explicit TapDB target."""
    values = _load_daycog_config()
    if values.get("COGNITO_USER_POOL_ID") != pool_id.strip():
        raise RuntimeError("--pool-id does not match the selected native auth config")
    if values.get("COGNITO_APP_CLIENT_ID") != client_id.strip():
        raise RuntimeError("--client-id does not match the selected native auth config")
    cfg_path = _write_auth_binding_to_tapdb_config(values)
    ccyo_out.success(f"Bound pool {pool_id} and client {client_id} to {cfg_path}")


@cognito_app.command("status")
def cognito_status() -> None:
    """Show the exact target and its selected native flat auth config."""
    pool_id, path, values = _resolve_bound_daycog_config(Environment.target)
    expected_port, source, errors, _ = _validate_bound_cognito_uris(values)
    if errors:
        raise RuntimeError("; ".join(errors))
    for label, value in (
        ("Pool ID", pool_id),
        ("Auth config", str(path)),
        ("Region", values["COGNITO_REGION"]),
        ("Client ID", values["COGNITO_APP_CLIENT_ID"]),
        ("Client", values["COGNITO_CLIENT_NAME"]),
        ("Domain", values.get("COGNITO_DOMAIN", "(not set)")),
        ("Callback", values.get("COGNITO_CALLBACK_URL", "(not set)")),
        ("Logout", values.get("COGNITO_LOGOUT_URL", "(not set)")),
        ("AWS profile", values.get("AWS_PROFILE", "(not set)")),
    ):
        ccyo_out.print_text(f"{label}: {value}")
    ccyo_out.print_text(f"TapDB UI port: {expected_port} ({source})")


@cognito_app.command("list-pools")
def cognito_list_pools(
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS profile (required unless present in the selected native auth config)",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        "-r",
        help="AWS region (required unless present in the selected native auth config)",
    ),
) -> None:
    """List Cognito pools in the selected region via daycog."""
    env = Environment.target
    _, selected_region, selected_profile = _resolve_pool_command_context(
        env,
        region=region,
        profile=profile,
    )
    args = ["list-pools", "--region", selected_region]
    args.extend(["--profile", selected_profile])
    _run_daycog_printing(args)


@cognito_app.command("list-apps")
def cognito_list_apps(
    pool_name: str = typer.Option(
        ..., "--pool-name", help="Explicit Cognito pool name"
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS profile (required unless present in the selected native auth config)",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        "-r",
        help="AWS region (required unless present in the selected native auth config)",
    ),
) -> None:
    """List app clients for a Cognito pool via daycog."""
    env = Environment.target
    selected_pool, selected_region, selected_profile = _resolve_pool_command_context(
        env, pool_name=pool_name, region=region, profile=profile
    )
    args = ["list-apps", "--pool-name", selected_pool, "--region", selected_region]
    args.extend(["--profile", selected_profile])
    _run_daycog_printing(args)


@cognito_app.command("add-app")
def cognito_add_app(
    app_name: str = typer.Option(..., "--app-name", help="New app client name"),
    callback_url: str = typer.Option(..., "--callback-url", help="OAuth callback URL"),
    pool_name: str = typer.Option(
        ..., "--pool-name", help="Explicit Cognito pool name"
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS profile (required unless present in the selected native auth config)",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        "-r",
        help="AWS region (required unless present in the selected native auth config)",
    ),
    logout_url: Optional[str] = typer.Option(
        None, "--logout-url", help="Optional logout URL"
    ),
    secret_file: Optional[Path] = typer.Option(
        None, "--secret-file", help="New absolute file for a confidential client secret"
    ),
    oauth_flows: str = typer.Option("code", "--oauth-flows", help="OAuth flows CSV"),
    scopes: str = typer.Option(
        "openid,email,profile", "--scopes", help="OAuth scopes CSV"
    ),
    idps: str = typer.Option("COGNITO", "--idp", help="Identity providers CSV"),
    read_attributes: Optional[str] = typer.Option(
        None,
        "--read-attributes",
        help="Explicit readable Cognito attributes CSV for the selected pool",
    ),
    explicit_auth_flows: Optional[str] = typer.Option(
        None, "--explicit-auth-flows", help="Explicit authentication flows CSV"
    ),
    set_default: bool = typer.Option(
        False,
        "--set-default",
        help="Print the native reminder to update the selected auth-config file",
    ),
) -> None:
    """Create a new app client in the pool via daycog."""
    env = Environment.target
    selected_pool, selected_region, selected_profile = _resolve_pool_command_context(
        env, pool_name=pool_name, region=region, profile=profile
    )
    args = [
        "add-app",
        "--pool-name",
        selected_pool,
        "--app-name",
        app_name,
        "--callback-url",
        callback_url,
        "--oauth-flows",
        oauth_flows,
        "--scopes",
        scopes,
        "--idp",
        idps,
        "--region",
        selected_region,
    ]
    args.extend(["--profile", selected_profile])
    if logout_url:
        args.extend(["--logout-url", logout_url])
    if secret_file is not None:
        args.extend(["--secret-file", _credential_path(secret_file, "--secret-file")])
    if read_attributes is not None:
        args.extend(["--read-attributes", read_attributes])
    if explicit_auth_flows is not None:
        args.extend(["--explicit-auth-flows", explicit_auth_flows])
    if set_default:
        args.append("--set-default")
    _run_daycog_printing(args)


@cognito_app.command("edit-app")
def cognito_edit_app(
    app_name: Optional[str] = typer.Option(
        None, "--app-name", help="Existing app client name"
    ),
    client_id: Optional[str] = typer.Option(
        None, "--client-id", help="Existing app client ID"
    ),
    new_app_name: Optional[str] = typer.Option(
        None, "--new-app-name", help="Rename app client"
    ),
    callback_url: Optional[str] = typer.Option(
        None, "--callback-url", help="Override callback URL"
    ),
    logout_url: Optional[str] = typer.Option(
        None, "--logout-url", help="Override logout URL"
    ),
    oauth_flows: Optional[str] = typer.Option(
        None, "--oauth-flows", help="OAuth flows CSV"
    ),
    scopes: Optional[str] = typer.Option(None, "--scopes", help="OAuth scopes CSV"),
    idps: Optional[str] = typer.Option(None, "--idp", help="Identity providers CSV"),
    read_attributes: Optional[str] = typer.Option(
        None,
        "--read-attributes",
        help="Readable Cognito attributes CSV for the selected pool",
    ),
    explicit_auth_flows: Optional[str] = typer.Option(
        None, "--explicit-auth-flows", help="Explicit authentication flows CSV"
    ),
    set_default: bool = typer.Option(
        False,
        "--set-default",
        help="Print the native reminder to update the selected auth-config file",
    ),
    pool_name: str = typer.Option(
        ..., "--pool-name", help="Explicit Cognito pool name"
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS profile (required unless present in the selected native auth config)",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        "-r",
        help="AWS region (required unless present in the selected native auth config)",
    ),
) -> None:
    """Edit an existing app client in the pool via daycog."""
    env = Environment.target
    selector = _app_selector(app_name, client_id)

    selected_pool, selected_region, selected_profile = _resolve_pool_command_context(
        env, pool_name=pool_name, region=region, profile=profile
    )
    args = ["edit-app", "--pool-name", selected_pool, "--region", selected_region]
    args.extend(["--profile", selected_profile])
    args.extend(selector)
    if new_app_name:
        args.extend(["--new-app-name", new_app_name])
    if callback_url:
        args.extend(["--callback-url", callback_url])
    if logout_url:
        args.extend(["--logout-url", logout_url])
    if oauth_flows:
        args.extend(["--oauth-flows", oauth_flows])
    if scopes:
        args.extend(["--scopes", scopes])
    if idps:
        args.extend(["--idp", idps])
    if read_attributes is not None:
        args.extend(["--read-attributes", read_attributes])
    if explicit_auth_flows is not None:
        args.extend(["--explicit-auth-flows", explicit_auth_flows])
    if set_default:
        args.append("--set-default")
    _run_daycog_printing(args)


@cognito_app.command("remove-app")
def cognito_remove_app(
    app_name: Optional[str] = typer.Option(None, "--app-name", help="App client name"),
    client_id: Optional[str] = typer.Option(None, "--client-id", help="App client ID"),
    pool_name: str = typer.Option(
        ..., "--pool-name", help="Explicit Cognito pool name"
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS profile (required unless present in the selected native auth config)",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        "-r",
        help="AWS region (required unless present in the selected native auth config)",
    ),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation"),
) -> None:
    """Remove an app client from the pool via daycog."""
    env = Environment.target
    selector = _app_selector(app_name, client_id)

    selected_pool, selected_region, selected_profile = _resolve_pool_command_context(
        env, pool_name=pool_name, region=region, profile=profile
    )
    args = ["remove-app", "--pool-name", selected_pool, "--region", selected_region]
    args.extend(["--profile", selected_profile])
    args.extend(selector)
    if force:
        args.append("--force")
    _run_daycog_printing(args)


@cognito_app.command("add-google-idp")
def cognito_add_google_idp(
    app_name: Optional[str] = typer.Option(None, "--app-name", help="App client name"),
    client_id: Optional[str] = typer.Option(None, "--client-id", help="App client ID"),
    pool_name: str = typer.Option(
        ..., "--pool-name", help="Explicit Cognito pool name"
    ),
    profile: Optional[str] = typer.Option(
        None,
        "--profile",
        help="AWS profile (required unless present in the selected native auth config)",
    ),
    region: Optional[str] = typer.Option(
        None,
        "--region",
        "-r",
        help="AWS region (required unless present in the selected native auth config)",
    ),
    google_client_json: Path = typer.Option(
        ...,
        "--google-client-json",
        help="Absolute path to private Google web client JSON",
    ),
    attribute_map: str = typer.Option(
        ..., "--attribute-map", help="Comma-separated Cognito=Google claim pairs"
    ),
    scopes: str = typer.Option(
        "openid email profile", "--scopes", help="Google authorize scopes"
    ),
) -> None:
    """Configure Google IdP for a pool/app via daycog."""
    env = Environment.target
    selector = _app_selector(app_name, client_id)

    selected_pool, selected_region, selected_profile = _resolve_pool_command_context(
        env, pool_name=pool_name, region=region, profile=profile
    )
    args = [
        "add-google-idp",
        "--pool-name",
        selected_pool,
        "--region",
        selected_region,
        "--scopes",
        scopes,
    ]
    args.extend(["--profile", selected_profile])
    args.extend(selector)
    args.extend(_google_options(google_client_json, attribute_map))
    _run_daycog_printing(args)


@cognito_app.command("fix-auth-flows")
def cognito_fix_auth_flows() -> None:
    """Enable required auth flows on the active daycog app client."""
    env = Environment.target
    try:
        _resolve_bound_daycog_config(env)
    except RuntimeError as e:
        ccyo_out.error(f"{e}")
        raise typer.Exit(1)
    _run_daycog_printing(["fix-auth-flows"])


@config_app.command("print")
def cognito_config_print() -> None:
    """Print the explicitly selected native daycog auth config."""
    _run_daycog_printing(["auth-config", "print"])


def _auth_config_command(
    operation: str,
    *,
    pool_name: Optional[str],
    pool_id: Optional[str],
    client_name: Optional[str],
    client_id: Optional[str],
    profile: str,
    region: str,
) -> None:
    if bool(pool_name) == bool(pool_id) or not (pool_name or pool_id or "").strip():
        raise RuntimeError("Select exactly one explicit --pool-name or --pool-id")
    if (
        bool(client_name) == bool(client_id)
        or not (client_name or client_id or "").strip()
    ):
        raise RuntimeError("Select exactly one explicit --client-name or --client-id")
    if not profile.strip() or not region.strip():
        raise RuntimeError("Explicit --profile and --region are required")
    args = ["auth-config", operation, "--profile", profile, "--region", region]
    for flag, value in (
        ("--pool-name", pool_name),
        ("--pool-id", pool_id),
        ("--client-name", client_name),
        ("--client-id", client_id),
    ):
        if value:
            args.extend([flag, value])
    _run_daycog_printing(args)


@config_app.command("create")
def cognito_config_create(
    pool_name: Optional[str] = typer.Option(
        None, "--pool-name", help="Exact existing pool name"
    ),
    pool_id: Optional[str] = typer.Option(
        None, "--pool-id", help="Exact existing pool ID"
    ),
    client_name: Optional[str] = typer.Option(
        None, "--client-name", help="Exact existing app client name"
    ),
    client_id: Optional[str] = typer.Option(
        None, "--client-id", help="Exact existing app client ID"
    ),
    profile: str = typer.Option(..., "--profile", help="Explicit existing AWS profile"),
    region: str = typer.Option(..., "--region", "-r", help="Explicit AWS region"),
) -> None:
    """Import existing pool/client state through native daycog auth-config create."""
    _auth_config_command(
        "create",
        pool_name=pool_name,
        pool_id=pool_id,
        client_name=client_name,
        client_id=client_id,
        profile=profile,
        region=region,
    )


@config_app.command("update")
def cognito_config_update(
    pool_name: Optional[str] = typer.Option(
        None, "--pool-name", help="Exact existing pool name"
    ),
    pool_id: Optional[str] = typer.Option(
        None, "--pool-id", help="Exact existing pool ID"
    ),
    client_name: Optional[str] = typer.Option(
        None, "--client-name", help="Exact existing app client name"
    ),
    client_id: Optional[str] = typer.Option(
        None, "--client-id", help="Exact existing app client ID"
    ),
    profile: str = typer.Option(..., "--profile", help="Explicit existing AWS profile"),
    region: str = typer.Option(..., "--region", "-r", help="Explicit AWS region"),
) -> None:
    """Update the selected file through native daycog auth-config update."""
    _auth_config_command(
        "update",
        pool_name=pool_name,
        pool_id=pool_id,
        client_name=client_name,
        client_id=client_id,
        profile=profile,
        region=region,
    )


@cognito_app.command("add-user")
def cognito_add_user(
    email: str = typer.Argument(..., help="User email"),
    password_file: Path = typer.Option(
        ...,
        "--password-file",
        help="New absolute file for the generated temporary password",
    ),
    role: str = typer.Option("user", "--role", "-r", help="tapdb role: admin|user"),
    display_name: Optional[str] = typer.Option(
        None,
        "--name",
        "-n",
        help="Optional display name for TAPDB actor user",
    ),
    email_verified: bool = typer.Option(
        ...,
        "--email-verified/--email-unverified",
        help="Explicit email verification state",
    ),
) -> None:
    """Create a Cognito user in the TAPDB-bound pool via daycog."""
    env = Environment.target
    email = email.strip().lower()
    if not email:
        raise typer.BadParameter("Email is required for Cognito and TAPDB")
    if role not in ("admin", "user"):
        ccyo_out.error(f"Invalid role: {role}. Must be admin or user")
        raise typer.Exit(1)

    # The authenticated operator, never the newly created account, is the
    # initiator. Require it before asking Cognito to create a remote user.
    actor = invocation_attribution()
    if actor is None:
        raise typer.BadParameter("Explicit root --attribution is required for add-user")

    try:
        pool_id, auth_config_path, _ = _resolve_bound_daycog_config(env)
    except RuntimeError as e:
        ccyo_out.error(f"{e}")
        raise typer.Exit(1)

    args = [
        "add-user",
        email,
        "--email-verified" if email_verified else "--email-unverified",
        "--password-file",
        _credential_path(password_file, "--password-file"),
    ]
    _run_daycog(args)

    try:
        _ensure_actor_user_row(
            env,
            attribution=actor,
            email=email,
            role=role,
            display_name=display_name,
        )
    except Exception as exc:
        ccyo_out.error(
            "Cognito user created, but TapDB actor provisioning failed "
            f"({type(exc).__name__}). Resolve the local actor without recreating the account."
        )
        raise typer.Exit(1) from None

    ccyo_out.success(f"Created Cognito user: {email}")
    ccyo_out.print_text(f"  Pool: [dim]{pool_id}[/dim]")
    ccyo_out.print_text(f"  Daycog auth config: [dim]{auth_config_path}[/dim]")
    ccyo_out.print_text(f"  tapdb role: [dim]{role}[/dim]")
