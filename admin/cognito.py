"""Cognito runtime resolution helpers for TAPDB Admin."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Optional

from daylily_tapdb.cli.cognito import REQUIRED_COGNITO_CLIENT_NAME
from daylily_tapdb.cli.db_config import get_db_config


@dataclass(frozen=True)
class TapdbPoolConfig:
    """Resolved Cognito config for a specific user pool."""

    pool_id: str
    app_client_id: str
    app_client_secret: str = field(repr=False)
    client_name: str
    region: str
    aws_profile: Optional[str]
    domain: str
    callback_url: str
    logout_url: str
    source_file: Path


def resolve_tapdb_pool_config(env_name: Optional[str] = None) -> TapdbPoolConfig:
    """Resolve TAPDB Cognito runtime config for the explicit target."""
    _ = env_name
    cfg = get_db_config()
    pool_id = (cfg.get("cognito_user_pool_id") or "").strip()
    if not pool_id:
        raise RuntimeError(
            "TAPDB Cognito is not configured for the explicit target. "
            "Set target.cognito_user_pool_id in tapdb config."
        )

    app_client_id = (cfg.get("cognito_app_client_id") or "").strip()
    region = (cfg.get("cognito_region") or "").strip()
    client_name = (cfg.get("cognito_client_name") or "").strip()
    if client_name != REQUIRED_COGNITO_CLIENT_NAME:
        raise RuntimeError(
            f"TAPDB config must set cognito_client_name={REQUIRED_COGNITO_CLIENT_NAME!r} "
            f"(got {client_name!r})"
        )
    if not app_client_id:
        raise RuntimeError(
            "TAPDB Cognito app client is not configured for the explicit target. "
            "Set target.cognito_app_client_id in tapdb config."
        )
    if not region:
        raise RuntimeError(
            "TAPDB Cognito region is not configured for the explicit target. "
            "Set target.cognito_region in tapdb config."
        )

    return TapdbPoolConfig(
        pool_id=pool_id,
        app_client_id=app_client_id,
        app_client_secret=(cfg.get("cognito_app_client_secret") or "").strip(),
        client_name=client_name,
        region=region,
        aws_profile=(cfg.get("aws_profile") or "").strip() or None,
        domain=(cfg.get("cognito_domain") or "").strip(),
        callback_url=(cfg.get("cognito_callback_url") or "").strip(),
        logout_url=(cfg.get("cognito_logout_url") or "").strip(),
        source_file=Path(str(cfg["config_path"])),
    )


def get_cognito_admin_client(env_name: Optional[str] = None):
    """Use the pinned native admin boundary for password and account operations."""
    return _admin_client(resolve_tapdb_pool_config(env_name))


@lru_cache(maxsize=8)
def _admin_client(pool_cfg: TapdbPoolConfig):
    from daylily_auth_cognito.admin.client import CognitoAdminClient

    return CognitoAdminClient(
        region=pool_cfg.region,
        user_pool_id=pool_cfg.pool_id,
        app_client_id=pool_cfg.app_client_id,
        app_client_secret=pool_cfg.app_client_secret or None,
        aws_profile=pool_cfg.aws_profile,
    )


def get_cognito_token_verifier(env_name: Optional[str] = None):
    """Build the native verifier for paired ID and access tokens."""
    return _token_verifier(resolve_tapdb_pool_config(env_name))


@lru_cache(maxsize=8)
def _token_verifier(pool_cfg: TapdbPoolConfig):
    from daylily_auth_cognito.runtime import CognitoVerifier

    return CognitoVerifier(
        region=pool_cfg.region,
        user_pool_id=pool_cfg.pool_id,
        client_id=pool_cfg.app_client_id,
    )


def clear_cognito_auth_cache() -> None:
    """Clear cached native admin clients and token verifiers."""
    _admin_client.cache_clear()
    _token_verifier.cache_clear()
