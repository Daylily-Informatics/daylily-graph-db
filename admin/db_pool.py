"""Admin GUI database pooling helpers.

The admin GUI used to create a fresh SQLAlchemy Engine per request and dispose it
on exit. That defeats pooling (and is extremely slow for Aurora due to SSL/IAM
handshake costs).

This module provides:
- A single shared Engine per process (per env) with proper pooling.
- Per-request connection wrappers that provide `session_scope()` and audit
  attribution via `SET LOCAL session.current_username`.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Generator, Optional

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import URL, Engine
from sqlalchemy.orm import Session, sessionmaker

from daylily_tapdb.aurora.connection import AuroraConnectionBuilder
from daylily_tapdb.cli.db_config import (
    get_admin_settings,
    get_db_config,
)

logger = logging.getLogger(__name__)


def _admin_settings(env_name: str) -> dict[str, object]:
    _ = env_name
    return get_admin_settings()


def _parse_bool(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    raw = str(value).strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def _audit_username_for_session(value: Optional[str]) -> str:
    return (value or "").strip() or "unknown"


def _set_audit_username(session: Session, username: Optional[str]) -> None:
    """Set per-transaction audit username for TAPDB triggers (best-effort)."""
    try:
        session.execute(
            text("SET LOCAL session.current_username = :username"),
            {"username": _audit_username_for_session(username)},
        )
    except Exception as exc:
        # Don't break requests for audit attribution issues.
        logger.warning("Could not set session audit username: %s", exc)


def _require_schema_name(cfg: dict[str, str], *, env_name: str) -> str:
    schema_name = str(cfg.get("schema_name") or "").strip()
    if not schema_name:
        raise RuntimeError(
            "Config for explicit TapDB target is missing required field: schema_name"
        )
    return schema_name


def _set_search_path(session: Session, schema_name: str) -> None:
    """Set per-transaction PostgreSQL search_path for TAPDB queries."""
    bind = getattr(session, "bind", None)
    dialect = getattr(bind, "dialect", None)
    dialect_name = str(getattr(dialect, "name", "") or "").strip().lower()
    if dialect_name != "postgresql":
        return
    session.execute(
        text("SELECT set_config('search_path', :schema_name, true)"),
        {"schema_name": schema_name},
    )


@dataclass(frozen=True)
class EngineBundle:
    env_name: str
    engine: Engine
    SessionFactory: sessionmaker
    cfg: dict[str, str]
    schema_name: str


class AdminDBConnection:
    """Per-request DB wrapper backed by a shared Engine + SessionFactory."""

    def __init__(self, bundle: EngineBundle):
        self._bundle = bundle
        self.app_username: Optional[str] = None
        self.attribution = None

    def __enter__(self) -> "AdminDBConnection":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        # Intentionally do not dispose the pooled engine here.
        return False

    @contextmanager
    def session_scope(self, commit: bool = False) -> Generator[Session, None, None]:
        from admin.db_metrics import db_username_var

        session = self._bundle.SessionFactory()
        trans = session.begin()
        token = db_username_var.set(_audit_username_for_session(self.app_username))
        try:
            from daylily_tapdb.security_context import (
                TapdbTransactionContext,
                apply_transaction_context,
                invocation_attribution,
            )

            cfg = self._bundle.cfg
            apply_transaction_context(
                session,
                TapdbTransactionContext(
                    config_identity=str(cfg["config_path"]),
                    schema_name=self._bundle.schema_name,
                    domain_code=cfg["domain_code"],
                    owner_repo_name=cfg["owner_repo_name"],
                    tenant_id=cfg.get("tenant_id") or None,
                    actor=_audit_username_for_session(self.app_username),
                    allow_global_rows=bool(cfg.get("allow_global_claims")),
                    additional_tenant_ids=tuple(cfg.get("additional_tenant_ids", ())),
                    attribution=self.attribution
                    if self.attribution is not None
                    else invocation_attribution(),
                ),
            )
            yield session
            if commit:
                trans.commit()
            else:
                trans.rollback()
        except Exception:
            trans.rollback()
            raise
        finally:
            db_username_var.reset(token)
            session.close()

    def close(self) -> None:
        """No-op: pooled engine lifecycle is process-scoped."""
        return None


_engine_lock = threading.Lock()
_bundles_by_env: dict[str, EngineBundle] = {}


def _create_engine(
    url: URL,
    *,
    echo_sql: bool,
    env_name: str,
) -> Engine:
    settings = _admin_settings(env_name)
    pool_size = int(settings.get("db_pool_size") or 5)
    max_overflow = int(settings.get("db_max_overflow") or 10)
    pool_timeout = int(settings.get("db_pool_timeout") or 30)
    pool_recycle = int(settings.get("db_pool_recycle") or 1800)

    return create_engine(
        url,
        echo=echo_sql,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
        pool_recycle=pool_recycle,
        pool_pre_ping=True,
    )


def _attach_aurora_password_provider(
    engine: Engine,
    *,
    region: str,
    host: str,
    port: int,
    user: str,
    aws_profile: Optional[str],
    iam_auth: bool,
    secret_arn: Optional[str],
    password: str,
) -> Callable:
    """Ensure each new pool connection gets a fresh Aurora credential."""

    def _on_do_connect(dialect, conn_rec, cargs, cparams):
        _ = dialect, conn_rec, cargs
        if iam_auth:
            cparams["password"] = AuroraConnectionBuilder.get_iam_auth_token(
                region=region,
                host=host,
                port=port,
                user=user,
                profile=aws_profile,
            )
        else:
            if secret_arn:
                cparams["password"] = AuroraConnectionBuilder.get_secret_password(
                    secret_arn=secret_arn,
                    region=region,
                )
                return
            if not password:
                raise ValueError(
                    "Aurora connection requires a password or secret_arn when iam_auth is disabled"
                )
            cparams["password"] = password

    event.listen(engine, "do_connect", _on_do_connect)
    return _on_do_connect


def _build_engine_for_cfg(cfg: dict[str, str], *, env_name: str) -> Engine:
    _require_schema_name(cfg, env_name=env_name)
    engine_type = (cfg.get("engine_type") or "local").strip().lower()
    echo_sql = _parse_bool(os.environ.get("ECHO_SQL"), default=False)

    host = str(cfg["host"]).strip()
    hostaddr = str(cfg.get("hostaddr") or "").strip()
    port = int(str(cfg["port"]).strip())
    database = str(cfg["database"]).strip()
    user = str(cfg["user"]).strip()
    password = str(cfg.get("password") or "")
    secret_arn = str(cfg.get("secret_arn") or "").strip() or None

    if engine_type == "aurora":
        region = str(cfg.get("region") or "us-west-2").strip()
        iam_auth = _parse_bool(cfg.get("iam_auth"), default=True)
        aws_profile = (
            str(cfg.get("aws_profile") or "").strip()
            or (os.environ.get("AWS_PROFILE") or "").strip()
            or None
        )
        sslrootcert = cfg.get("sslrootcert")
        ca_error = (
            "Aurora admin runtime requires target.sslrootcert to name an "
            "existing absolute CA bundle file"
        )
        if (
            not isinstance(sslrootcert, str)
            or not sslrootcert
            or sslrootcert != sslrootcert.strip()
        ):
            raise ValueError(ca_error)
        ca_path = Path(sslrootcert)
        if not ca_path.is_absolute() or not ca_path.is_file():
            raise ValueError(ca_error)
        url = URL.create(
            "postgresql+psycopg2",
            username=user,
            password=None,  # provided via do_connect for IAM or static password
            host=host,
            port=port,
            database=database,
            query={
                **({"hostaddr": hostaddr} if hostaddr else {}),
                "sslmode": "verify-full",
                "sslrootcert": str(ca_path),
            },
        )
        engine = _create_engine(url, echo_sql=echo_sql, env_name=env_name)
        _attach_aurora_password_provider(
            engine,
            region=region,
            host=host,
            port=port,
            user=user,
            aws_profile=aws_profile,
            iam_auth=iam_auth,
            secret_arn=secret_arn,
            password=password,
        )
        return engine

    url = URL.create(
        "postgresql+psycopg2",
        username=user,
        password=password or None,
        host=host,
        port=port,
        database=database,
    )
    return _create_engine(url, echo_sql=echo_sql, env_name=env_name)


def get_engine_bundle(env_name: str = "target") -> EngineBundle:
    """Return (and cache) the shared engine bundle for the explicit target."""
    _ = env_name
    env = "target"
    with _engine_lock:
        cached = _bundles_by_env.get(env)
        if cached is not None:
            return cached

        cfg = get_db_config()
        schema_name = _require_schema_name(cfg, env_name=env)
        engine = _build_engine_for_cfg(cfg, env_name=env)
        from admin.db_metrics import maybe_install_engine_metrics

        maybe_install_engine_metrics(engine, env_name=env)
        SessionFactory = sessionmaker(bind=engine)
        bundle = EngineBundle(
            env_name=env,
            engine=engine,
            SessionFactory=SessionFactory,
            cfg=cfg,
            schema_name=schema_name,
        )
        _bundles_by_env[env] = bundle
        return bundle


def get_db_connection(env_name: str = "target") -> AdminDBConnection:
    """Create a per-request AdminDBConnection backed by the cached Engine."""
    _ = env_name
    return AdminDBConnection(get_engine_bundle(env_name))


def dispose_all_engines() -> None:
    """Dispose all cached engines (process shutdown)."""
    with _engine_lock:
        bundles = list(_bundles_by_env.values())
        _bundles_by_env.clear()

    for bundle in bundles:
        try:
            bundle.engine.dispose()
        except Exception as exc:
            logger.warning(
                "Error disposing engine for env %s: %s", bundle.env_name, exc
            )


def _clear_engine_cache_for_tests() -> None:
    """Test helper: clear cached engines and dispose them."""
    dispose_all_engines()
