"""Verified host identities and native TapDB transaction attribution."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi import Depends, HTTPException, Request

from daylily_tapdb.security_context import Attribution, canonical_additional_tenant_ids
from daylily_tapdb.web.runtime import request_target


def bind_request_target(config_path: str) -> Callable:
    """Bind the same request snapshot for independent and composed routers."""
    target = Path(config_path)
    if not target.is_absolute():
        raise ValueError("An explicit absolute TapDB config_path is required")

    async def select_target(request: Request):
        with request_target(target, request.scope):
            missing = object()
            previous = getattr(request.state, "tapdb_config_path", missing)
            request.state.tapdb_config_path = str(target)
            try:
                yield
            finally:
                if previous is missing:
                    del request.state.tapdb_config_path
                else:
                    request.state.tapdb_config_path = previous

    return select_target


def authenticated_attribution(
    user: dict[str, Any],
    conn: Any,
    *,
    operation_id: str | None = None,
    reason: str | None = None,
) -> Attribution:
    """Use authenticated native actor identity or an explicit host identity.

    Username/email is display context, not an inferred stable external subject.
    Hosts must supply actor_issuer/actor_subject from their authentication layer.
    """
    cfg = conn._bundle.cfg
    if user.get("actor_issuer") and user.get("actor_subject"):
        issuer, subject = user["actor_issuer"], user["actor_subject"]
        if user.get("authentication_source") == "host" and user.get(
            "actor_kind"
        ) not in ("human", "service"):
            raise ValueError("authenticated requests require an explicit actor_kind")
    elif (
        user.get("authentication_source") == "host"
        or "actor_issuer" in user
        or "actor_subject" in user
    ):
        raise ValueError(
            "authenticated requests require explicit actor_issuer and actor_subject"
        )
    elif user.get("euid"):
        issuer = f"tapdb:{cfg['domain_code']}:{cfg['owner_repo_name']}"
        subject = user["euid"]
    elif type(user.get("uid")) is int and user["uid"] > 0:
        issuer = f"tapdb:{cfg['database']}:{cfg['schema_name']}:{cfg['domain_code']}:{cfg['owner_repo_name']}"
        subject = str(user["uid"])
    else:
        raise ValueError(
            "authenticated stable actor issuer/subject is required for TapDB writes"
        )
    return Attribution(
        user.get("actor_kind", "human"),
        issuer,
        subject,
        str(cfg["client_id"]),
        str(uuid4()),
        str(uuid4()) if operation_id is None else operation_id,
        reason,
    )


def _exact_identity(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and value.isprintable()
    )


def require_host_scope(
    identity: Mapping[str, Any], *, cfg: Mapping[str, Any]
) -> None:
    """Reject less than full scope before any local lookup or provisioning."""
    primary = str(cfg.get("tenant_id") or "") or None
    allowed = canonical_additional_tenant_ids(cfg.get("additional_tenant_ids", ()))
    tenant = identity.get("tenant_id")
    try:
        additional = canonical_additional_tenant_ids(
            identity.get("additional_tenant_ids", ())
        )
        if tenant is not None and (
            not isinstance(tenant, str) or str(UUID(tenant)) != tenant
        ):
            raise ValueError
    except ValueError as exc:
        raise HTTPException(403, "tapdb_gui_tenant_denied") from exc
    if (
        tenant != primary
        or additional != allowed
        or (
            cfg.get("allow_global_claims") is True
            and identity.get("allow_global_claims") is not True
        )
    ):
        raise HTTPException(403, "tapdb_gui_tenant_denied")


def require_host_identity(
    identity: Any, *, cfg: Mapping[str, Any]
) -> dict[str, Any]:
    """Admit a host actor authorized for this entire immutable runtime binding.

    Database RLS grants the role its full configured scope. Selecting one member
    of a multi-tenant role in a request would not restrict its SQL reads. A host
    must use a narrower binding for actors with less access.
    """
    if (
        not isinstance(identity, Mapping)
        or not _exact_identity(identity.get("username"))
        or "tenant_id" not in identity
    ):
        raise HTTPException(401, "tapdb_host_identity_required")
    if identity.get("is_active") is not True:
        raise HTTPException(403, "tapdb_gui_inactive_user")
    if identity.get("require_password_change"):
        raise HTTPException(403, "tapdb_gui_password_change_required")
    if identity.get("role") not in ("user", "admin"):
        raise HTTPException(403, "tapdb_host_role_required")
    require_host_scope(identity, cfg=cfg)
    if identity.get("actor_kind") not in ("human", "service") or not all(
        _exact_identity(identity.get(key)) for key in ("actor_issuer", "actor_subject")
    ):
        raise HTTPException(401, "tapdb_host_actor_required")
    return {**identity, "authentication_source": "host"}


def host_dependencies(
    *, require_user: Callable, require_admin: Callable, target_config: Callable
) -> tuple[Callable, Callable]:
    """Use the host's credential verifier and its additional admin decision."""
    if not callable(require_user) or not callable(require_admin):
        raise TypeError("TapDB requires callable user and administrator dependencies")

    async def authenticated(
        request: Request, identity=Depends(require_user)
    ) -> dict[str, Any]:
        actor = require_host_identity(identity, cfg=target_config())
        request.state.user = actor
        return actor

    async def administrator(
        request: Request,
        actor=Depends(authenticated),
        decision=Depends(require_admin),
    ) -> dict[str, Any]:
        # A guard may return True or the verified admin principal. A different
        # principal cannot replace the actor used for audit and service receipts.
        if actor["role"] != "admin":
            raise HTTPException(403, "tapdb_gui_admin_required")
        if decision is not True:
            if not isinstance(decision, Mapping) or any(
                decision.get(key) != actor.get(key)
                for key in (
                    "username",
                    "role",
                    "actor_issuer",
                    "actor_subject",
                    "actor_kind",
                    "tenant_id",
                    "is_active",
                    "additional_tenant_ids",
                    "allow_global_claims",
                )
            ):
                raise HTTPException(403, "tapdb_gui_admin_required")
        request.state.user = actor
        return actor

    return authenticated, administrator
