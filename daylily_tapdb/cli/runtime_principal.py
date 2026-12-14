"""Thin public CLI for explicit runtime principal bootstrap and binding."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer

from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.cli.output import dry_run_requested as _preview_requested
from daylily_tapdb.cli.output import emit_document, preview_or_emit
from daylily_tapdb.runtime_principal import (
    bind_runtime_principal,
    bootstrap_runtime_principal,
    set_object_reference_access,
    set_runtime_identity_access,
)

runtime_principal_app = typer.Typer(
    help="Constrained runtime login preparation and receipt-bound access with runtime TEMP denial"
)


def _apply(requested: bool) -> bool:
    return requested and not _preview_requested()


@runtime_principal_app.command("bootstrap")
def bootstrap(
    apply: bool = typer.Option(
        False,
        "--apply",
        help="Create/validate only target.user and grant CONNECT to the existing exact database",
    ),
) -> dict[str, Any] | None:
    """Default: offline configuration-only plan with no connections or changes."""
    try:
        result = bootstrap_runtime_principal(get_db_config(), apply=_apply(apply))
    except Exception as exc:
        # Driver errors can include server-side statements and credentials.
        from daylily_tapdb.runtime_principal import RuntimePrincipalError

        message = (
            str(exc) if isinstance(exc, RuntimePrincipalError) else type(exc).__name__
        )
        raise typer.BadParameter(
            f"Runtime principal bootstrap failed: {message}"
        ) from None
    return preview_or_emit(result)


@runtime_principal_app.command("identity-access")
def identity_access(
    user_uid: int = typer.Option(..., "--user-uid", min=1),
    user_euid: str = typer.Option(..., "--user-euid"),
    enabled: bool = typer.Option(..., "--grant/--revoke"),
    reason: str = typer.Option(..., "--reason"),
    receipt: Path = typer.Option(..., "--receipt"),
    apply: bool = typer.Option(False, "--apply"),
) -> None:
    """Plan, then apply one exact authorization-only user grant for target.user.

    No user enumeration, ordinary object access, issuer reassignment or token
    changes. Apply requires the unchanged plan and existing operator context.
    """
    try:
        result = set_runtime_identity_access(
            get_db_config(),
            user_uid=user_uid,
            user_euid=user_euid,
            enabled=enabled,
            reason=reason,
            receipt_path=receipt,
            apply=_apply(apply),
        )
    except Exception as exc:
        from daylily_tapdb.runtime_principal import RuntimePrincipalError

        message = (
            str(exc) if isinstance(exc, RuntimePrincipalError) else type(exc).__name__
        )
        raise typer.BadParameter(f"Runtime identity access failed: {message}") from None
    emit_document(result)


@runtime_principal_app.command("object-reference-access")
def object_reference_access(
    template_version: str = typer.Option(
        ..., "--template-version", help="Exact canonical template version, 2.0 or 3.0"
    ),
    enabled: bool = typer.Option(..., "--grant/--revoke"),
    reason: str = typer.Option(..., "--reason"),
    receipt: Path = typer.Option(..., "--receipt"),
    apply: bool = typer.Option(False, "--apply"),
) -> None:
    """Plan or apply registration of canonical object references by the bound runtime."""
    from daylily_tapdb.runtime_principal import RuntimePrincipalError

    try:
        result = set_object_reference_access(
            get_db_config(),
            template_version=template_version,
            enabled=enabled,
            reason=reason,
            receipt_path=receipt,
            apply=_apply(apply),
        )
    except Exception as exc:
        message = (
            str(exc) if isinstance(exc, RuntimePrincipalError) else type(exc).__name__
        )
        raise typer.BadParameter(f"Object-reference access failed: {message}") from None
    emit_document(result)


@runtime_principal_app.command("bind")
def bind(
    hosted_config_identity: str | None = typer.Option(None, "--hosted-config-identity"),
    receipt: Path = typer.Option(
        ...,
        "--receipt",
        help="Absolute plan receipt path: create in plan mode, validate and consume with --apply",
    ),
    apply: bool = typer.Option(
        False,
        "--apply",
        help="Apply reviewed CONNECT/schema grants, immutable scope, and database TEMP restriction; existing runtime sessions must be restarted",
    ),
) -> dict[str, Any] | None:
    """Bind existing schema access and deny runtime temporary-object creation.

    The plan discloses database-wide PUBLIC TEMP revocation. Apply does not
    terminate existing sessions or apply/reset/seed the schema.
    """
    try:
        cfg = get_db_config()
        if hosted_config_identity is not None:
            from daylily_tapdb.integrity_lifecycle import _adoption_runtime

            cfg = _adoption_runtime(dict(cfg, hosted_config_identity=hosted_config_identity))
        result = bind_runtime_principal(
            cfg,
            apply=_apply(apply),
            receipt_path=receipt,
            preview_only=_preview_requested(),
        )
    except Exception as exc:
        from daylily_tapdb.runtime_principal import RuntimePrincipalError

        message = (
            str(exc) if isinstance(exc, RuntimePrincipalError) else type(exc).__name__
        )
        raise typer.BadParameter(
            f"Runtime principal binding failed: {message}"
        ) from None
    return preview_or_emit(result)
