"""Host bridge types for embedded TapDB web surfaces."""

from __future__ import annotations

from collections.abc import Awaitable
from dataclasses import dataclass, field
from inspect import isawaitable
from typing import Any, Callable, Mapping

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse

TapdbUrlResolver = str | Callable[[Request], str]
TapdbHostUser = Mapping[str, Any] | None
TapdbUserResolver = Callable[[Request], TapdbHostUser | Awaitable[TapdbHostUser]]
TapdbContextResolver = Callable[[Request], Mapping[str, Any]]


@dataclass(frozen=True)
class TapdbHostNavLink:
    """Single host-shell navigation link exposed to TapDB templates."""

    label: str
    href: str


@dataclass(frozen=True)
class TapdbHostBridge:
    """Declarative host integration contract for TapDB web surfaces."""

    auth_mode: str = "tapdb"
    service_name: str = ""
    app_name: str = "TAPDB"
    shell_title: str = ""
    shell_subtitle: str = ""
    home_url: TapdbUrlResolver = "/"
    login_url: TapdbUrlResolver = "/login"
    logout_url: TapdbUrlResolver | None = "/logout"
    change_password_url: TapdbUrlResolver | None = "/change-password"
    resolve_user: TapdbUserResolver | None = None
    extra_context: TapdbContextResolver | None = None
    nav_links: tuple[TapdbHostNavLink, ...] = field(default_factory=tuple)
    extra_stylesheets: tuple[str, ...] = field(default_factory=tuple)
    template_override_dirs: tuple[str, ...] = field(default_factory=tuple)


def resolve_bridge_url(value: TapdbUrlResolver | None, request: Request) -> str:
    """Resolve a bridge URL or callable into a request-aware string."""

    if value is None:
        return ""
    if callable(value):
        return str(value(request) or "").strip()
    return str(value or "").strip()


def normalize_host_user(payload: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Project display fields without inventing, coercing or rewriting claims.

    require_host_identity checks the same raw fields as the headless API.
    In particular an omitted tenant must remain distinct from explicit null.
    """

    if not isinstance(payload, Mapping) or not payload:
        return None
    return {
        "authentication_source": "host",
        **{
            key: payload[key]
            for key in (
                "uid",
                "username",
                "email",
                "role",
                "actor_kind",
                "actor_issuer",
                "actor_subject",
                "tenant_id",
                "additional_tenant_ids",
                "allow_global_claims",
                "is_active",
                "require_password_change",
            )
            if key in payload
        },
        "display_name": str(
            payload.get("display_name")
            or payload.get("name")
            or payload.get("full_name")
            or payload.get("email")
            or payload.get("username")
            or ""
        ).strip(),
    }


def resolve_host_shell(
    bridge: TapdbHostBridge | None, request: Request
) -> dict[str, Any]:
    """Build request-local shell context consumed by TapDB templates."""

    if bridge is None:
        return {
            "active": False,
            "service_name": "tapdb",
            "app_name": "TAPDB",
            "shell_title": "",
            "shell_subtitle": "",
            "home_url": "",
            "login_url": "",
            "logout_url": "",
            "change_password_url": "",
            "nav_links": [],
            "extra_stylesheets": [],
        }

    return {
        "active": True,
        "service_name": str(bridge.service_name or "tapdb").strip() or "tapdb",
        "app_name": str(bridge.app_name or "TAPDB").strip() or "TAPDB",
        "shell_title": str(bridge.shell_title or "").strip(),
        "shell_subtitle": str(bridge.shell_subtitle or "").strip(),
        "home_url": resolve_bridge_url(bridge.home_url, request),
        "login_url": resolve_bridge_url(bridge.login_url, request),
        "logout_url": resolve_bridge_url(bridge.logout_url, request),
        "change_password_url": resolve_bridge_url(bridge.change_password_url, request),
        "nav_links": [
            {"label": str(item.label).strip(), "href": str(item.href).strip()}
            for item in bridge.nav_links
            if str(item.label).strip() and str(item.href).strip()
        ],
        "extra_stylesheets": [
            str(item).strip() for item in bridge.extra_stylesheets if str(item).strip()
        ],
    }


def resolve_host_context(
    bridge: TapdbHostBridge | None, request: Request
) -> dict[str, Any]:
    """Resolve optional host-supplied template context."""

    if bridge is None or bridge.extra_context is None:
        return {}
    payload = bridge.extra_context(request)
    if not isinstance(payload, Mapping):
        return {}
    return dict(payload)


def _requested_path(request: Request) -> str:
    root_path = str(request.scope.get("root_path") or "").rstrip("/")
    path = str(request.scope.get("path") or "")
    target = (
        path
        if path == root_path or path.startswith(root_path + "/")
        else root_path + path
    )
    query_string = request.scope.get("query_string") or b""
    if query_string:
        target = f"{target}?{query_string.decode('utf-8')}"
    return target or "/"


def _is_api_scope(scope: Mapping[str, Any]) -> bool:
    if "tapdb_gui_route" in scope:
        route = scope["tapdb_gui_route"]
        return route == "/api" or route.startswith("/api/")
    path = str(scope.get("path") or "")
    if path == "/api" or path.startswith("/api/"):
        return True
    root_path = str(scope.get("root_path") or "").rstrip("/")
    if not root_path:
        return False
    mounted_api = f"{root_path}/api"
    return path == mounted_api or path.startswith(f"{mounted_api}/")


async def resolve_host_user(
    bridge: TapdbHostBridge, request: Request
) -> dict[str, Any] | None:
    """Resolve a verified host identity for a direct router or a mounted app."""
    if bridge.resolve_user is None:
        return None
    identity = bridge.resolve_user(request)
    if isawaitable(identity):
        identity = await identity
    return normalize_host_user(identity)


class TapdbHostBridgeMount:
    """ASGI wrapper that gates mounted TapDB UIs through host authentication."""

    def __init__(self, app: Any, bridge: TapdbHostBridge) -> None:
        self.app = app
        self.bridge = bridge

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or self.bridge.auth_mode != "host_session":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "")
        if path in {"/healthz", "/readyz"}:
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        user = await resolve_host_user(self.bridge, request)
        if user is None:
            if _is_api_scope(scope):
                await JSONResponse(
                    status_code=401,
                    content={"detail": "host_session_required"},
                )(scope, receive, send)
                return

            login_url = resolve_bridge_url(self.bridge.login_url, request) or "/login"
            await RedirectResponse(login_url, status_code=302)(scope, receive, send)
            return
        if user.get("is_active") is not True:
            await JSONResponse(
                status_code=403, content={"detail": "tapdb_gui_inactive_user"}
            )(scope, receive, send)
            return

        scoped = dict(scope)
        scoped["tapdb_host_user"] = user
        scoped["tapdb_requested_path"] = _requested_path(request)
        await self.app(scoped, receive, send)
