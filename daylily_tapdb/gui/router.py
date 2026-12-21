"""Canonical standalone and embeddable TapDB GUI."""

from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    HTMLResponse,
    PlainTextResponse,
    Response,
)
from jinja2 import ChoiceLoader, Environment, FileSystemLoader, select_autoescape
from starlette.middleware.trustedhost import TrustedHostMiddleware

from admin.auth import native_session_key
from admin.db_metrics import (
    request_method_var,
    request_path_var,
    stop_all_writers,
)
from admin.db_pool import dispose_all_engines
from admin.domain_access import (
    build_allowed_origin_regex,
    build_trusted_hosts,
    is_allowed_origin,
    validate_allowed_origins,
)
from daylily_tapdb import __version__
from daylily_tapdb.cli.db_config import get_admin_settings
from daylily_tapdb.services.saved_federation import RECALL
from daylily_tapdb.services.saved_queries import QueryExecutor
from daylily_tapdb.templates.loader import ConfigIssue
from daylily_tapdb.web import management
from daylily_tapdb.web.bridge import (
    TapdbHostBridge,
    TapdbHostBridgeMount,
    _is_api_scope,
    _requested_path,
    resolve_bridge_url,
    resolve_host_context,
    resolve_host_shell,
    resolve_host_user,
)
from daylily_tapdb.web.dag_v2 import DagV2Limits, mount_tapdb_dag_surfaces
from daylily_tapdb.web.principal import require_host_identity
from daylily_tapdb.web.runtime import dispose_all_runtime_engines, request_target

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"


def _build_templates(bridge: TapdbHostBridge | None) -> Environment:
    override_dirs: list[str] = []
    if bridge is not None:
        override_dirs = [
            str(Path(item).expanduser().resolve())
            for item in bridge.template_override_dirs
            if str(item).strip() and Path(item).expanduser().exists()
        ]
    loaders = [FileSystemLoader(path) for path in override_dirs]
    loaders.append(FileSystemLoader(str(TEMPLATES_DIR)))
    env = Environment(
        loader=ChoiceLoader(loaders),
        autoescape=select_autoescape(["html", "htm", "xml"]),
    )
    env.globals["tapdb_gui_base_path"] = gui_base_path
    env.globals["tapdb_gui_url"] = gui_url
    env.globals["tapdb_gui_nav_links"] = gui_nav_links
    env.globals["tapdb_gui_host_shell"] = lambda request: resolve_host_shell(
        bridge, request
    )
    env.globals["tapdb_gui_host_context"] = lambda request: resolve_host_context(
        bridge, request
    )
    env.globals["tapdb_version"] = __version__
    return env


def gui_base_path(request: Request) -> str:
    root = str(request.scope.get("root_path") or "").rstrip("/")
    return root + request.scope.get("tapdb_gui_prefix", "")


def gui_url(request: Request, path: str) -> str:
    suffix = "/" + str(path or "/").lstrip("/")
    return f"{gui_base_path(request)}{suffix}"


def gui_nav_links(request: Request, shell: dict[str, Any]) -> list[dict[str, str]]:
    """Merge host shell navigation with TapDB's built-in GUI links."""

    user = getattr(getattr(request, "state", None), "user", {}) or {}
    is_admin = str(user.get("role") or "").strip().lower() == "admin"
    built_in = [
        {"label": "Overview", "href": gui_url(request, "/admin/overview")},
        {"label": "Search", "href": gui_url(request, "/search")},
        {"label": "Graph", "href": gui_url(request, "/graph")},
        {"label": "Templates", "href": gui_url(request, "/templates")},
        {"label": "Audit", "href": gui_url(request, "/audit")},
        {"label": "Help", "href": gui_url(request, "/help")},
    ]
    if is_admin:
        built_in.extend(
            [
                {
                    "label": "Readiness",
                    "href": gui_url(request, "/admin/readiness"),
                },
                {
                    "label": "Inventory",
                    "href": gui_url(request, "/admin/inventory"),
                },
                {
                    "label": "Meridian",
                    "href": gui_url(request, "/admin/meridian"),
                },
                {"label": "Metrics", "href": gui_url(request, "/admin/metrics")},
                {"label": "Runtime", "href": gui_url(request, "/admin/runtime")},
                {"label": "Backups", "href": gui_url(request, "/admin/backups")},
            ]
        )
    account_url = shell.get("change_password_url") or gui_url(
        request, "/change-password"
    )
    logout_url = shell.get("logout_url") or gui_url(request, "/logout")
    built_in.extend(
        [
            {"label": "Password", "href": str(account_url)},
            {"label": "Sign out", "href": str(logout_url)},
        ]
    )
    candidates = list(shell.get("nav_links") or []) + built_in
    seen_labels: set[str] = set()
    seen_hrefs: set[str] = set()
    links: list[dict[str, str]] = []
    for item in candidates:
        label = str(item.get("label") or "").strip()
        href = str(item.get("href") or "").strip()
        if not label or not href:
            continue
        label_key = label.casefold()
        href_key = href.rstrip("/") or href
        if label_key in seen_labels or href_key in seen_hrefs:
            continue
        seen_labels.add(label_key)
        seen_hrefs.add(href_key)
        links.append({"label": label, "href": href})
    return links


def gui_url_with_query(request: Request, path: str, **query: str) -> str:
    base = gui_url(request, path)
    clean = {key: value for key, value in query.items() if str(value or "").strip()}
    if not clean:
        return base
    return f"{base}?{urlencode(clean)}"


async def require_tapdb_gui_user(request: Request) -> dict[str, Any]:
    """Require a host-injected or TapDB-authenticated GUI user."""

    host_user = request.scope.get("tapdb_host_user")
    if host_user is not None:
        if not isinstance(host_user, dict) or not host_user.get("username"):
            raise HTTPException(status_code=401, detail="host_session_required")
        user = host_user
    else:
        from admin.auth import get_current_user

        user = await get_current_user(request)
    if not user:
        if _is_api_scope(request.scope):
            raise HTTPException(status_code=401, detail="tapdb_gui_auth_required")
        location = gui_url_with_query(request, "/login", next=_requested_path(request))
        raise HTTPException(status_code=302, headers={"Location": location})
    if user.get("is_active", True) is not True:
        raise HTTPException(status_code=403, detail="tapdb_gui_inactive_user")
    if user.get("require_password_change"):
        if _is_api_scope(request.scope):
            raise HTTPException(
                status_code=403, detail="tapdb_gui_password_change_required"
            )
        raise HTTPException(
            status_code=302,
            headers={"Location": gui_url(request, "/change-password")},
        )
    if host_user is not None or user.get("authentication_source") == "host":
        config_path = getattr(request.state, "tapdb_config_path", None)
        if config_path is None:
            config_path = request.app.state.tapdb_config_path
        user = require_host_identity(
            user, cfg=management.host_target_config(config_path)
        )
    elif user.get("euid") and type(user.get("uid")) is int and user["uid"] > 0:
        user = {**user, "authentication_source": "tapdb"}
    request.state.user = user
    return user


async def require_tapdb_gui_admin(
    user: dict[str, Any] = Depends(require_tapdb_gui_user),
) -> dict[str, Any]:
    role = str(user.get("role") or "").strip().lower()
    if role != "admin":
        raise HTTPException(status_code=403, detail="tapdb_gui_admin_required")
    return user


def _render(
    templates: Environment,
    request: Request,
    template_name: str,
    *,
    user: dict[str, Any],
    **context: Any,
) -> HTMLResponse:
    html = templates.get_template(template_name).render(
        request=request,
        user=user,
        **context,
    )
    return HTMLResponse(html)


def _parse_json_object(raw: str, *, label: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=400, detail=f"{label} invalid JSON: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail=f"{label} must be a JSON object")
    return payload


async def _read_urlencoded_form(request: Request) -> dict[str, str]:
    content_type = str(request.headers.get("content-type") or "").split(";", 1)[0]
    if content_type and content_type != "application/x-www-form-urlencoded":
        raise HTTPException(
            status_code=415,
            detail="TapDB GUI form posts require application/x-www-form-urlencoded",
        )
    body = (await request.body()).decode("utf-8")
    parsed = parse_qs(body, keep_blank_values=True)
    return {key: values[-1] if values else "" for key, values in parsed.items()}


def _template_properties_form_json(template_payload: dict[str, Any]) -> str:
    json_addl = template_payload.get("json_addl")
    if not isinstance(json_addl, dict):
        return "{}"
    properties = json_addl.get("properties")
    if not isinstance(properties, dict):
        return "{}"
    return json.dumps(properties, indent=2, sort_keys=True)


def _builder_value(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def _builder_seed_from_template(
    template: dict[str, Any],
    *,
    seed_euid: str = "",
) -> dict[str, Any]:
    json_addl = template.get("json_addl") if isinstance(template, dict) else {}
    json_addl = json_addl if isinstance(json_addl, dict) else {}
    properties = json_addl.get("properties") if isinstance(json_addl, dict) else {}
    properties = properties if isinstance(properties, dict) else {}
    property_rows = [
        {"key": str(key), "value": _builder_value(value)}
        for key, value in properties.items()
    ] or [{"key": "", "value": ""}]

    child_rows: list[dict[str, Any]] = []
    layouts = json_addl.get("instantiation_layouts")
    editable_layouts = isinstance(layouts, list) and all(
        isinstance(layout, dict)
        and set(layout).issubset(
            {"relationship_type", "name_pattern", "child_templates"}
        )
        and layout.get("name_pattern") in (None, "{parent_name}_{index}")
        and isinstance(layout.get("child_templates"), list)
        and len(layout["child_templates"]) == 1
        and isinstance(layout["child_templates"][0], dict)
        and set(layout["child_templates"][0]).issubset({"template_code", "count"})
        for layout in layouts
    )
    if isinstance(layouts, list):
        for layout in layouts:
            if not isinstance(layout, dict):
                continue
            relationship_type = str(layout.get("relationship_type") or "contains")
            child_templates = layout.get("child_templates")
            if not isinstance(child_templates, list):
                continue
            for child in child_templates:
                if not isinstance(child, dict):
                    continue
                template_code = str(child.get("template_code") or "").strip()
                count = child.get("count")
                child_rows.append(
                    {
                        "template_code": template_code,
                        "count": count if isinstance(count, int) and count > 0 else 1,
                        "relationship_type": relationship_type,
                    }
                )
    if not child_rows:
        child_rows = [
            {"template_code": "", "count": 1, "relationship_type": "contains"}
        ]

    return {
        "seed_euid": seed_euid,
        "name": str(template.get("name") or ""),
        "category": str(template.get("category") or ""),
        "type": str(template.get("type") or ""),
        "subtype": str(template.get("subtype") or ""),
        "version": str(template.get("version") or "1.0"),
        "instance_prefix": str(template.get("instance_prefix") or ""),
        "polymorphic_discriminator": template["polymorphic_discriminator"],
        "instance_polymorphic_identity": template["instance_polymorphic_identity"],
        "properties": property_rows,
        "children": child_rows,
        "editable_layouts": editable_layouts,
    }


def _template_editor_context(
    payload: dict[str, Any],
    *,
    seed_template: dict[str, Any] | None = None,
) -> dict[str, Any]:
    templates = payload.get("templates") if isinstance(payload, dict) else None
    first_template = templates[0] if isinstance(templates, list) and templates else None

    if isinstance(first_template, dict):
        builder_seed = _builder_seed_from_template(
            first_template,
            seed_euid=str(seed_template.get("euid") or "") if seed_template else "",
        )
    else:
        raise ValueError(
            "Template editor requires an explicit nonempty definition pack"
        )

    return {
        "raw_json": json.dumps(payload, indent=2, sort_keys=True),
        "builder_seed": builder_seed,
        "seed_template": seed_template,
    }


def create_tapdb_gui_router(
    *,
    config_path: str,
    host_bridge: TapdbHostBridge | None = None,
    saved_query_executors: Mapping[str, QueryExecutor] | None = None,
) -> APIRouter:
    """Build the embeddable TapDB GUI router."""

    resolved_config_path = str(config_path or "").strip()
    if not resolved_config_path:
        raise ValueError("config_path is required for TapDB GUI")
    templates = _build_templates(host_bridge)

    async def bind_gui_route(request: Request):
        # Resolve the local path through the router. FastAPI can retain nested
        # routers lazily, and an ASGI mount contributes a separate root_path.
        route = request.scope["route"]
        params = {k: request.path_params[k] for k in route.param_convertors}
        relative = str(router.url_path_for(route.name, **params))
        root = request.scope.get("root_path", "").rstrip("/")
        path = request.scope["path"].removeprefix(root)
        if not path.endswith(relative):
            raise RuntimeError("Matched path does not identify the TapDB route")
        request.scope["tapdb_gui_route"] = relative
        request.scope["tapdb_gui_prefix"] = path.removesuffix(relative)

    dependencies = [bind_gui_route]
    if host_bridge is not None and host_bridge.auth_mode == "host_session":
        if not callable(host_bridge.resolve_user):
            raise ValueError("A host_session bridge requires resolve_user")

        async def bind_host_user(request: Request):
            # A full app mount already authenticates before reaching the router.
            # Direct include_router mounts must never fall through to native auth.
            if request.scope.get("tapdb_host_user") is not None:
                return
            actor = await resolve_host_user(host_bridge, request)
            if actor is None:
                if _is_api_scope(request.scope):
                    raise HTTPException(401, "host_session_required")
                raise HTTPException(
                    302,
                    headers={
                        "Location": resolve_bridge_url(host_bridge.login_url, request)
                    },
                )
            request.scope["tapdb_host_user"] = actor

        dependencies.append(bind_host_user)

    api = management.build_management_surface(
        config_path=resolved_config_path,
        require_user=require_tapdb_gui_user,
        require_admin=require_tapdb_gui_admin,
        saved_query_executors=saved_query_executors,
        request_dependencies=dependencies,
    )
    router = api.router

    @router.get("/static/tapdb-gui.css")
    async def gui_css():
        css_path = BASE_DIR / "static" / "css" / "tapdb-gui.css"
        graph_css = css_path.with_name("tapdb-graph-browser.css")
        return HTMLResponse(
            css_path.read_text(encoding="utf-8")
            + "\n"
            + graph_css.read_text(encoding="utf-8"),
            media_type="text/css",
        )

    @router.get("/static/tapdb-ui.js")
    async def gui_tapdb_ui_js():
        js_path = BASE_DIR / "static" / "js" / "tapdb-ui.js"
        return HTMLResponse(
            js_path.read_text(encoding="utf-8"), media_type="application/javascript"
        )

    @router.get("/static/tapdb-search.js")
    async def gui_search_js():
        path = BASE_DIR / "static" / "js" / "tapdb-search.js"
        return Response(
            path.read_text(encoding="utf-8"), media_type="application/javascript"
        )

    @router.get("/static/tapdb-api.js")
    async def gui_api_js():
        path = BASE_DIR / "static" / "js" / "tapdb-api.js"
        return Response(
            path.read_text(encoding="utf-8"), media_type="application/javascript"
        )

    @router.get("/static/tapdb-json-editor.js")
    async def gui_json_editor_js():
        js_path = BASE_DIR / "static" / "js" / "tapdb-json-editor.js"
        return HTMLResponse(
            js_path.read_text(encoding="utf-8"), media_type="application/javascript"
        )

    @router.get("/static/tapdb-graph.js")
    async def gui_graph_js():
        # Keep one static asset request. Embedded clients can also consume
        # the read-only modules directly from the package without this page.
        directory = BASE_DIR / "static" / "js"
        assets = (
            "tapdb-graph-model.js",
            "tapdb-graph-renderers.js",
            "tapdb-graph-browser.js",
            "tapdb-graph.js",
        )
        return HTMLResponse(
            ";\n".join(
                (directory / name).read_text(encoding="utf-8") for name in assets
            ),
            media_type="application/javascript",
        )

    @router.get("/", response_class=HTMLResponse)
    async def home(
        request: Request,
        user: dict[str, Any] = Depends(require_tapdb_gui_user),
    ):
        overview = await api.overview_api(user=user)
        recent = await api.audit_api(
            user=user,
            euid="",
            changed_by="",
            operation_type="ALL",
            limit=10,
            cursor=None,
        )
        return _render(
            templates,
            request,
            "overview.html",
            user=user,
            overview=overview,
            recent_audit=recent,
        )

    @router.get("/admin/overview", response_class=HTMLResponse)
    async def overview_page(
        request: Request,
        user: dict[str, Any] = Depends(require_tapdb_gui_user),
    ):
        return await home(request=request, user=user)

    @router.get("/audit", response_class=HTMLResponse)
    async def audit_page(
        request: Request,
        euid: str = "",
        changed_by: str = "",
        operation_type: str = "ALL",
        limit: int = Query(50, ge=1, le=500),
        cursor: str = "",
        user: dict[str, Any] = Depends(require_tapdb_gui_user),
    ):
        audit = await api.audit_api(
            euid=euid,
            changed_by=changed_by,
            operation_type=operation_type,
            limit=limit,
            cursor=cursor,
            user=user,
        )
        next_cursor = audit.get("page", {}).get("next_cursor")
        return _render(
            templates,
            request,
            "audit.html",
            user=user,
            audit=audit,
            next_url=(
                gui_url_with_query(
                    request, "/audit", **audit["filters"], cursor=next_cursor
                )
                if next_cursor
                else None
            ),
        )

    @router.get("/help", response_class=HTMLResponse)
    async def help_page(
        request: Request,
        user: dict[str, Any] = Depends(require_tapdb_gui_user),
    ):
        return _render(
            templates,
            request,
            "help.html",
            user=user,
        )

    @router.get("/search", response_class=HTMLResponse)
    async def search_page(
        request: Request,
        user: dict[str, Any] = Depends(require_tapdb_gui_user),
    ):
        return _render(
            templates,
            request,
            "search.html",
            user=user,
            query=request.query_params,
            recall_enabled=RECALL in (saved_query_executors or {}),
        )

    @router.get("/templates", response_class=HTMLResponse)
    async def templates_page(
        request: Request,
        repository_pack: str = "",
        repository_error: str = "",
        user: dict[str, Any] = Depends(require_tapdb_gui_user),
        catalog: dict[str, Any] = Depends(api.templates_api),
    ):
        inventory = None
        if repository_pack and str(user.get("role") or "").lower() == "admin":
            try:
                inventory = await api.templates_repository_status_api(
                    repository_pack=repository_pack, user=user
                )
            except HTTPException as exc:
                inventory = {"status": "failed", "error": exc.detail, "items": []}
        statuses = {
            item["stored_euid"]: item["status"]
            for item in (inventory or {}).get("items", [])
            if item.get("stored_euid")
        }
        rows = [
            {**row, "repository_status": statuses.get(row["euid"], "pending")}
            for row in catalog["items"]
        ]
        return _render(
            templates,
            request,
            "templates.html",
            user=user,
            items=rows,
            category=catalog["category"],
            truncated=catalog["truncated"],
            repository_pack=repository_pack,
            repository_inventory=inventory,
            repository_error=repository_error,
        )

    @router.get("/templates/new", response_class=HTMLResponse)
    async def template_new_page(
        request: Request,
        user: dict[str, Any] = Depends(require_tapdb_gui_admin),
        seed: dict[str, Any] = Depends(api.template_seed_api),
    ):
        return _render(
            templates,
            request,
            "template_editor.html",
            user=user,
            **_template_editor_context(
                seed["payload"], seed_template=seed["seed_template"]
            ),
            issues=[],
            saved=None,
        )

    @router.get("/templates/validate", response_class=HTMLResponse)
    async def template_validate_get_page(
        request: Request,
        user: dict[str, Any] = Depends(require_tapdb_gui_admin),
        seed: dict[str, Any] = Depends(api.template_seed_api),
    ):
        return _render(
            templates,
            request,
            "template_editor.html",
            user=user,
            **_template_editor_context(
                seed["payload"], seed_template=seed["seed_template"]
            ),
            issues=[
                ConfigIssue(
                    level="info",
                    message="Use Validate after editing the template pack JSON.",
                )
            ],
            saved=None,
        )

    @router.post("/templates/validate", response_class=HTMLResponse)
    async def template_validate_page(
        request: Request,
        user: dict[str, Any] = Depends(require_tapdb_gui_admin),
    ):
        form = await _read_urlencoded_form(request)
        template_json = str(form.get("template_json") or "")
        payload = _parse_json_object(template_json, label="template_json")
        result = await api.template_validate_api(payload=payload, user=user)
        return _render(
            templates,
            request,
            "template_editor.html",
            user=user,
            **_template_editor_context(payload),
            issues=result["issues"],
            saved=None,
        )

    @router.get("/create/{template_euid}", response_class=HTMLResponse)
    async def create_page(
        request: Request,
        user: dict[str, Any] = Depends(require_tapdb_gui_admin),
        creation: dict[str, Any] = Depends(api.creation_template_api),
    ):
        return _render(
            templates,
            request,
            "create.html",
            user=user,
            **creation,
            error=None,
            form={
                "properties_json": _template_properties_form_json(creation["template"])
            },
        )

    @router.get("/graph", response_class=HTMLResponse)
    def graph_page(
        request: Request,
        start_euid: str = "",
        depth: int = Query(4, ge=0, le=10),
        max_nodes: int = Query(200, ge=1, le=1_000),
        max_edges: int = Query(500, ge=1, le=5_000),
        user: dict[str, Any] = Depends(require_tapdb_gui_user),
    ):
        return _render(
            templates,
            request,
            "graph.html",
            user=user,
            euid=start_euid,
            depth=depth,
            max_nodes=max_nodes,
            max_edges=max_edges,
        )

    @router.get("/object/{euid}/graph", response_class=HTMLResponse)
    def object_graph_page(
        request: Request,
        euid: str,
        depth: int = Query(4, ge=0, le=10),
        user: dict[str, Any] = Depends(require_tapdb_gui_user),
    ):
        return _render(
            templates,
            request,
            "graph.html",
            user=user,
            euid=euid,
            depth=depth,
            max_nodes=1_000,
            max_edges=500,
        )

    @router.get("/object/{euid}", response_class=HTMLResponse)
    async def object_page(
        request: Request,
        euid: str,
        notice: str = "",
        user: dict[str, Any] = Depends(require_tapdb_gui_user),
        context: dict[str, Any] = Depends(api.object_api),
    ):
        # FastAPI resolves the same authenticated API in-process for HTML.
        return _render(
            templates,
            request,
            "object.html",
            user=user,
            **context,
            notice=notice,
            json_text=json.dumps(
                context["obj"]["json_addl"] or {}, indent=2, sort_keys=True
            ),
        )

    @router.get("/admin/readiness", response_class=HTMLResponse)
    async def readiness_page(
        request: Request,
        user: dict[str, Any] = Depends(require_tapdb_gui_admin),
    ):
        return _render(
            templates,
            request,
            "readiness.html",
            user=user,
            readiness=await api.readiness_api(user=user),
        )

    @router.get("/admin/inventory", response_class=HTMLResponse)
    async def inventory_page(
        request: Request,
        user: dict[str, Any] = Depends(require_tapdb_gui_admin),
    ):
        try:
            inventory = await api.inventory_api(user=user)
            error = None
        except HTTPException as exc:
            inventory = None
            error = exc.detail
        return _render(
            templates,
            request,
            "inventory.html",
            user=user,
            inventory=inventory,
            error=error,
        )

    @router.get("/admin/meridian", response_class=HTMLResponse)
    async def meridian_page(
        request: Request,
        euid: str = "",
        prefix: str = "",
        spec_version: str = "",
        user: dict[str, Any] = Depends(require_tapdb_gui_admin),
    ):
        validation = await api.meridian_validate_api(
            euid=euid, prefix=prefix, spec_version=spec_version, user=user
        )
        return _render(
            templates,
            request,
            "meridian.html",
            user=user,
            **validation,
        )

    @router.get("/admin/metrics", response_class=HTMLResponse)
    async def metrics_page(
        request: Request,
        limit: int = Query(5000, ge=1, le=50000),
        user: dict[str, Any] = Depends(require_tapdb_gui_admin),
    ):
        metrics = await api.metrics_api(limit=limit, user=user)
        return _render(
            templates,
            request,
            "metrics.html",
            user=user,
            metrics=metrics,
            limit=limit,
        )

    @router.get("/admin/runtime", response_class=HTMLResponse)
    async def runtime_info_page(
        request: Request,
        user: dict[str, Any] = Depends(require_tapdb_gui_admin),
    ):
        return _render(
            templates,
            request,
            "runtime.html",
            user=user,
            runtime_info=await api.runtime_info_api(user=user),
        )

    @router.get("/admin/backups", response_class=HTMLResponse)
    def backups_page(
        request: Request,
        notice: str = "",
        error: str = "",
        user: dict[str, Any] = Depends(require_tapdb_gui_admin),
        backups: dict[str, Any] = Depends(api.backups_api),
    ):
        return _render(
            templates,
            request,
            "backups.html",
            user=user,
            backups=backups,
            notice=notice,
            error=error,
            create_url=gui_url(request, "/api/admin/backups"),
            verify_url_for=lambda ref: gui_url(
                request, f"/api/admin/backups/{ref}/verify"
            ),
            rehearse_url_for=lambda ref: gui_url(
                request, f"/api/admin/backups/{ref}/rehearse"
            ),
            restore_url_for=lambda ref: gui_url(
                request, f"/admin/backups/{ref}/restore"
            ),
            receipt_url_for=lambda rid: gui_url(
                request, f"/admin/backups/receipts/{rid}"
            ),
        )

    @router.get("/admin/backups/receipts/{receipt_id}", response_class=HTMLResponse)
    def backups_receipt(
        request: Request,
        user: dict[str, Any] = Depends(require_tapdb_gui_admin),
        receipt: dict[str, Any] = Depends(api.backup_receipt_api),
    ):
        checks = list(receipt["detail"].get("checks") or [])
        return _render(
            templates,
            request,
            "backup_receipt.html",
            user=user,
            receipt=receipt,
            checks=checks,
            failed_checks=[c for c in checks if c.get("status") == "fail"],
            backups_url=gui_url(request, "/admin/backups"),
        )

    @router.get("/admin/backups/{ref}/restore", response_class=HTMLResponse)
    def backups_restore_review(
        request: Request,
        ref: str,
        error: str = "",
        user: dict[str, Any] = Depends(require_tapdb_gui_admin),
        review: dict[str, Any] = Depends(api.backups_restore_review_api),
    ):
        return _render(
            templates,
            request,
            "restore_review.html",
            user=user,
            review=review,
            error=error,
            apply_url=gui_url(request, f"/api/admin/backups/{ref}/restore/apply"),
            stage_url=gui_url(request, f"/api/admin/backups/{ref}/restore/stage"),
            review_url=gui_url(request, f"/admin/backups/{ref}/restore"),
            backups_url=gui_url(request, "/admin/backups"),
        )

    return router


def create_tapdb_gui_app(
    *,
    config_path: str,
    host_bridge: TapdbHostBridge | None = None,
    saved_query_executors: Mapping[str, QueryExecutor] | None = None,
):
    """Build TapDB's single standalone and embeddable ASGI application."""

    resolved_config_path = management.target_path(config_path)
    target = Path(resolved_config_path)
    settings = get_admin_settings(config_path=resolved_config_path)
    target_name = str(settings.get("target_name") or "target").strip().lower()
    production_like = (
        bool(settings.get("production_like"))
        or target_name
        in {
            "prod",
            "production",
        }
        or target_name.startswith("prod-")
        or target_name.endswith("-prod")
    )
    auth_mode = str(settings.get("auth_mode") or "").strip().lower()
    if production_like:
        if auth_mode == "disabled":
            raise RuntimeError(
                "Refusing to start production-like TapDB GUI with disabled auth"
            )
        if (
            auth_mode == "shared_host"
            and not str(settings.get("shared_host_session_secret") or "").strip()
        ):
            raise RuntimeError(
                "Refusing to start production-like TapDB GUI shared_host auth "
                "without admin.auth.shared_host.session_secret"
            )
        if not str(settings.get("session_secret") or "").strip():
            raise RuntimeError(
                "Refusing to start production-like TapDB GUI without "
                "admin.session.secret"
            )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            stop_all_writers()
            dispose_all_engines()
            dispose_all_runtime_engines()

    app = FastAPI(
        title="TapDB GUI",
        description=(
            "Canonical TapDB object, lineage, audit, recovery, and DAG-v2 interface"
        ),
        version=__version__,
        lifespan=lifespan,
    )
    app.state.tapdb_host_bridge = host_bridge
    app.state.tapdb_gui_canonical = True
    app.state.tapdb_config_path = resolved_config_path

    @app.middleware("http")
    async def metrics_request_context(request: Request, call_next):
        token_path = request_path_var.set(request.url.path)
        token_method = request_method_var.set(request.method)
        try:
            with request_target(target, request.scope):
                return await call_next(request)
        finally:
            request_path_var.reset(token_path)
            request_method_var.reset(token_method)

    allow_local = not production_like
    allowed_origins = validate_allowed_origins(
        [str(item) for item in settings.get("allowed_origins") or []],
        allow_local=allow_local,
    )
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=build_trusted_hosts(allow_local=allow_local),
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_origin_regex=(
            None
            if allowed_origins
            else build_allowed_origin_regex(allow_local=allow_local)
        ),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def enforce_origin_allowlist(request: Request, call_next):
        origin = request.headers.get("origin")
        if origin and not is_allowed_origin(origin, allow_local=allow_local):
            return PlainTextResponse("Origin not allowed", status_code=403)
        return await call_next(request)

    templates = _build_templates(host_bridge)
    from daylily_tapdb.gui.auth_routes import create_tapdb_gui_auth_router

    if auth_mode == "tapdb" and not (
        host_bridge is not None and host_bridge.auth_mode == "host_session"
    ):
        if production_like:
            native_session_key(settings)
        app.include_router(create_tapdb_gui_auth_router(templates=templates))
    app.include_router(
        create_tapdb_gui_router(
            config_path=resolved_config_path,
            host_bridge=host_bridge,
            saved_query_executors=saved_query_executors,
        )
    )
    from daylily_tapdb.admin_health import install_tapdb_admin_health_routes

    install_tapdb_admin_health_routes(app, config_path=resolved_config_path)
    cfg = management.get_db_config(config_path=resolved_config_path)
    service_id = str(
        (host_bridge.service_name if host_bridge is not None else "")
        or cfg.get("client_id")
        or "tapdb"
    ).strip()
    display_name = str(
        (host_bridge.app_name if host_bridge is not None else "") or service_id
    ).strip()
    dag_mount = mount_tapdb_dag_surfaces(
        app,
        config_path=resolved_config_path,
        service_id=service_id,
        display_name=display_name,
        auth_dependency=require_tapdb_gui_user,
        limits=DagV2Limits(
            max_depth=8,
            max_nodes=1_000,
            max_search_page_size=100,
        ),
    )
    if not dag_mount.mounted:
        raise RuntimeError(f"TapDB DAG v2 mount failed: {dag_mount.diagnostic}")
    app.state.tapdb_dag_router_attached = True
    if host_bridge is not None and host_bridge.auth_mode == "host_session":
        return TapdbHostBridgeMount(app, host_bridge)
    return app
