"""Authenticated management endpoints for native and embedded API clients.

All endpoints are installed without importing browser or template dependencies.
The presentation layer consumes these same callables through FastAPI.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from meridian_euid import CodecError
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from admin.db_metrics import build_metrics_page_context
from daylily_tapdb import InstanceFactory, TemplateManager
from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.euid import parse_euid
from daylily_tapdb.external_references import (
    _BASE23_TEMPLATE_CODE,
    OPAQUE_IDENTIFIER_TEMPLATE_CODE,
    TAPDB_OBJECT_TEMPLATE_CODE,
    _canonical_xrf_filter,
    _is_xrf_coordinates,
)
from daylily_tapdb.factory import TemplateVersionError
from daylily_tapdb.governance import GovernanceContext
from daylily_tapdb.issuance import profile_from_config
from daylily_tapdb.models.template import generic_template
from daylily_tapdb.revisions import RevisionConflict
from daylily_tapdb.security_context import configured_graph_tenant_scope
from daylily_tapdb.services import gui_admin
from daylily_tapdb.services.gui_graph import read_graph
from daylily_tapdb.services.gui_lineage import (
    LineageInputError,
    add_object_lineage,
    object_relationships,
)
from daylily_tapdb.services.gui_templates import (
    _example_template_pack,
    _record_to_dict,
    _template_code,
    creation_template,
    seed_template_pack,
    template_catalog,
)
from daylily_tapdb.services.object_lookup import find_object_by_euid
from daylily_tapdb.services.object_operations import (
    ObjectSelector,
    repair_object,
    soft_delete_object,
    update_object,
)
from daylily_tapdb.services.object_search import search_objects
from daylily_tapdb.services.saved_queries import QueryExecutor, is_saved_definition
from daylily_tapdb.templates.loader import ConfigIssue
from daylily_tapdb.templates.repository import (
    export_repository_pack,
    import_repository_pack,
    repository_inventory,
    repository_pack_bytes,
)
from daylily_tapdb.templates.runtime import (
    RuntimeTemplatePack,
    TemplateExistsError,
    TemplatePermissionError,
    author_templates,
)
from daylily_tapdb.validation.governance import (
    assess_object,
    editor_data_for_object,
)
from daylily_tapdb.web.integrity import integrity_router
from daylily_tapdb.web.principal import (
    authenticated_attribution,
    bind_request_target,
    host_dependencies,
)
from daylily_tapdb.web.runtime import get_db
from daylily_tapdb.web.saved_queries import saved_queries_router

SEARCH_RECORD_TYPES = {"all", "template", "instance", "lineage"}
IMMUTABLE_OBJECT_FIELDS = {
    "kind",
    "record_type",
    "uid",
    "euid",
    "created_dt",
    "modified_dt",
    "category",
    "type",
    "subtype",
    "version",
    "template_uid",
    "template_ref",
    "template_euid",
    "polymorphic_discriminator",
}


def _object_detail_context(
    session: Any,
    euid: str,
    *,
    relationship_limit: int,
    children_after: int,
    parents_after: int,
) -> dict[str, Any]:
    obj, record_type = find_object_by_euid(session, euid)
    if obj is None or record_type is None:
        raise HTTPException(status_code=404, detail=f"Object not found: {euid}")
    payload = _record_to_dict(obj, record_type)
    relationships = object_relationships(
        session,
        obj,
        record_type,
        relationship_limit=relationship_limit,
        children_after=children_after,
        parents_after=parents_after,
    )
    from daylily_tapdb.ingestion.templates import managed

    def dedicated(record):
        return (
            _is_xrf_coordinates(record)
            or is_saved_definition(record)
            or managed(record)
            or (record.category == "governance" and record.type == "correction_receipt")
        )

    dedicated_definition = dedicated(obj)
    if record_type == "lineage":
        dedicated_definition = any(
            dedicated(item) for item in (obj.parent_instance, obj.child_instance)
        )
    return {
        "obj": payload,
        "record_type": record_type,
        **relationships,
        "manual_create_allowed": not dedicated(obj),
        "dedicated_definition": dedicated_definition,
        "editor": editor_data_for_object(session, euid),
    }


def _reject_immutable_object_fields(payload: dict[str, Any]) -> None:
    immutable = sorted(IMMUTABLE_OBJECT_FIELDS.intersection(payload))
    if immutable:
        raise HTTPException(
            status_code=400,
            detail=(
                "Immutable object field(s) cannot be edited through TapDB GUI/API: "
                + ", ".join(immutable)
            ),
        )


def _reject_unknown_payload_fields(
    payload: dict[str, Any], *, allowed: set[str]
) -> None:
    unknown = sorted(set(payload).difference(allowed))
    if unknown:
        raise HTTPException(
            status_code=400,
            detail="Unexpected payload field(s): " + ", ".join(unknown),
        )


async def _read_optional_json_object(request: Request) -> dict[str, Any]:
    body = await request.body()
    if not body.strip():
        return {}
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(
            status_code=400, detail=f"JSON body invalid: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    return payload


def _validate_template_payload(payload: dict[str, Any]) -> list[ConfigIssue]:
    try:
        RuntimeTemplatePack.model_validate(payload)
    except ValidationError as exc:
        return [ConfigIssue(level="error", message=str(exc))]
    return []


def _create_instance_from_template(
    session: Any,
    *,
    cfg: dict[str, Any],
    template_euid: str,
    name: str,
    properties: dict[str, Any],
    create_children: bool,
) -> dict[str, Any]:
    try:
        creation = creation_template(session, template_euid=template_euid)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    factory = InstanceFactory(TemplateManager(), domain_code=str(cfg["domain_code"]))
    instance = factory.create_instance(
        session,
        creation["template_code"],
        name=name.strip(),
        properties=properties,
        create_children=create_children,
        tenant_id=UUID(str(cfg["tenant_id"])) if cfg.get("tenant_id") else None,
    )
    return {
        "template_euid": creation["template"]["euid"],
        "template_code": creation["template_code"],
        "instance_euid": instance.euid,
        "record_revision": instance.record_revision,
        "create_children": create_children,
    }


def _create_object_repair(
    session: Any,
    *,
    cfg: dict[str, Any],
    euid: str,
    actor: str,
    reason: str,
    repair_payload: dict[str, Any],
    dry_run: bool = False,
) -> dict[str, Any]:
    try:
        return repair_object(
            session,
            ObjectSelector(euid=euid),
            domain_code=str(cfg.get("domain_code") or ""),
            actor=actor,
            reason=reason,
            repair_payload=repair_payload,
            dry_run=dry_run,
        )
    except LookupError as exc:
        message = str(exc)
        status = 404 if message.lower().startswith("object not found") else 422
        raise HTTPException(status_code=status, detail=message) from exc
    except RevisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _update_object_name(
    session: Any,
    *,
    euid: str,
    name: str,
    actor: str = "",
    dry_run: bool = False,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    value = str(name or "").strip()
    if not value:
        raise HTTPException(status_code=400, detail="name is required")
    obj, record_type = find_object_by_euid(session, euid)
    if obj is None or record_type is None:
        raise HTTPException(status_code=404, detail=f"Object not found: {euid}")
    if record_type == "template":
        raise HTTPException(status_code=403, detail="Templates are read-only")
    try:
        return update_object(
            session,
            ObjectSelector(euid=euid),
            {"name": value},
            actor=actor,
            dry_run=dry_run,
            expected_revision=expected_revision,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RevisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _update_object_status(
    session: Any,
    *,
    euid: str,
    bstatus: str,
    actor: str = "",
    dry_run: bool = False,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    status = str(bstatus or "").strip()
    if not status:
        raise HTTPException(status_code=400, detail="bstatus is required")
    obj, record_type = find_object_by_euid(session, euid)
    if obj is None or record_type is None:
        raise HTTPException(status_code=404, detail=f"Object not found: {euid}")
    if record_type == "template":
        raise HTTPException(status_code=403, detail="Templates are read-only")
    try:
        return update_object(
            session,
            ObjectSelector(euid=euid),
            {"bstatus": status},
            actor=actor,
            dry_run=dry_run,
            expected_revision=expected_revision,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RevisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _meridian_validation_payload(
    *,
    config_path: str,
    euid: str,
    prefix: str,
    spec_version: str,
) -> dict[str, Any]:
    cfg = get_db_config(config_path=config_path)
    governance = GovernanceContext.load(
        domain_code=str(cfg["domain_code"]),
        owner_repo_name=str(cfg["owner_repo_name"]),
        domain_registry_path=str(cfg["domain_registry_path"]),
        prefix_ownership_registry_path=str(cfg["prefix_ownership_registry_path"]),
        governance_authorization=cfg.get("governance_authorization"),
        issuance_profile=cfg["issuance_profile"],
    )
    euid_valid = None
    euid_error = None
    if euid:
        try:
            parse_euid(euid, spec_version=spec_version)
            euid_valid = True
        except CodecError as exc:
            euid_valid = False
            euid_error = exc.code
    prefix_owner = None
    prefix_error = None
    if prefix:
        try:
            prefix_owner = governance.require_prefix(prefix)
        except ValueError as exc:
            prefix_error = str(exc)
    return {
        "governance": governance,
        "domain_code": governance.domain_code,
        "euid": euid,
        "euid_valid": euid_valid,
        "euid_error": euid_error,
        "spec_version": spec_version,
        "prefix": prefix,
        "prefix_owner": prefix_owner,
        "prefix_error": prefix_error,
        "public_domain_registry": {
            "repository": governance.public_domain_registry_repository,
            "version": governance.public_domain_registry_version,
            "revision": governance.registry_revision,
            "index_url": governance.public_domain_registry_index_url,
        },
    }


def _readiness_payload(*, config_path: str, username: str) -> dict[str, Any]:
    cfg = get_db_config(config_path=config_path)
    checks: list[dict[str, Any]] = [
        {
            "name": "config",
            "ok": True,
            "detail": f"Loaded explicit config path: {config_path}",
        }
    ]
    governance = GovernanceContext.load(
        domain_code=str(cfg["domain_code"]),
        owner_repo_name=str(cfg["owner_repo_name"]),
        domain_registry_path=str(cfg["domain_registry_path"]),
        prefix_ownership_registry_path=str(cfg["prefix_ownership_registry_path"]),
        governance_authorization=cfg.get("governance_authorization"),
        issuance_profile=cfg["issuance_profile"],
    )
    checks.append(
        {
            "name": "governance",
            "ok": True,
            "detail": (
                f"Domain {governance.domain_code}; owner "
                f"{governance.owner_repo_name}; public registry "
                f"{governance.public_domain_registry_version}"
            ),
        }
    )
    with get_db(config_path) as conn:
        conn.app_username = username
        with conn.session_scope() as session:
            external_templates = (
                session.query(generic_template)
                .filter_by(
                    category="reference",
                    type="external_identifier",
                    is_deleted=False,
                )
                .filter(_canonical_xrf_filter(generic_template))
                .all()
            )
            external_template_codes = sorted(
                _template_code(template) for template in external_templates
            )
            external_templates_ready = external_template_codes == [
                OPAQUE_IDENTIFIER_TEMPLATE_CODE,
                TAPDB_OBJECT_TEMPLATE_CODE,
                _BASE23_TEMPLATE_CODE,
            ]
            template_count = len(
                session.query(generic_template)
                .filter_by(is_deleted=False)
                .limit(500)
                .all()
            )
    checks.append(
        {
            "name": "canonical_external_reference_templates",
            "ok": external_templates_ready,
            "detail": ", ".join(external_template_codes)
            or "Canonical external-reference templates are not seeded",
        }
    )
    checks.append(
        {
            "name": "template_inventory",
            "ok": bool(template_count),
            "detail": f"{template_count} active template(s) visible",
        }
    )
    return {
        "ready": all(check["ok"] for check in checks),
        "config_path": config_path,
        "client_id": cfg.get("client_id"),
        "domain_code": cfg.get("domain_code"),
        "owner_repo_name": cfg.get("owner_repo_name"),
        "public_domain_registry": {
            "repository": governance.public_domain_registry_repository,
            "version": governance.public_domain_registry_version,
            "revision": governance.registry_revision,
            "index_url": governance.public_domain_registry_index_url,
        },
        "checks": checks,
    }


def _overview_payload(*, config_path: str, username: str) -> dict[str, Any]:
    with get_db(config_path) as conn:
        conn.app_username = username
        with conn.session_scope() as session:
            return gui_admin.overview(session)


def _inventory_payload(*, config_path: str, username: str) -> dict[str, Any]:
    with get_db(config_path) as conn:
        conn.app_username = username
        with conn.session_scope() as session:
            return gui_admin.inventory(session)


def _audit_payload(
    *,
    config_path: str,
    user: dict[str, Any],
    euid: str,
    changed_by: str,
    operation_type: str,
    limit: int,
    cursor: str | None = None,
) -> dict[str, Any]:
    is_admin = str(user.get("role") or "").strip().lower() == "admin"
    current_identifier = str(user.get("username") or user.get("email") or "").strip()
    with get_db(config_path) as conn:
        conn.app_username = current_identifier
        initiator = authenticated_attribution(user, conn) if not is_admin else None
        with conn.session_scope() as session:
            return gui_admin.audit(
                session,
                is_admin=is_admin,
                current_identifier=current_identifier,
                initiator=initiator,
                euid=euid,
                changed_by=changed_by,
                operation_type=operation_type,
                limit=limit,
                cursor=cursor,
            )


async def _template_request(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(
            400, detail=f"template payload invalid JSON: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise HTTPException(400, detail="template payload must be a JSON object")
    return payload


def target_path(config_path: str) -> str:
    if not config_path or not Path(config_path).is_absolute():
        raise ValueError("An explicit absolute TapDB config_path is required")
    return str(Path(config_path).resolve())


def host_target_config(config_path: str):
    """Report a malformed host target before admitting the actor or opening a DB."""
    try:
        return get_db_config(config_path=config_path)
    except ValueError as exc:
        # Configuration errors may contain private paths and connection details.
        detail = "Invalid TapDB target configuration"
        if "invalid JSON" in str(exc):
            detail += " (invalid JSON)"
        raise HTTPException(status_code=422, detail=detail) from exc


def create_tapdb_api_router(
    *,
    config_path: str,
    require_user: Callable,
    require_admin: Callable,
    saved_query_executors: Mapping[str, QueryExecutor] | None = None,
    owner_validators: dict | None = None,
    additional_routers: Sequence[APIRouter] = (),
) -> APIRouter:
    """Install the management API with the owning service's auth dependencies.

    require_user returns a verified mapping. require_admin returns the same
    principal or True after the host authorizes the operation. See api-host.md
    for the exact runtime tenant binding and service-only permission rules.
    """
    target = target_path(config_path)
    authenticated, administrator = host_dependencies(
        require_user=require_user,
        require_admin=require_admin,
        target_config=lambda: host_target_config(target),
    )
    return build_management_surface(
        config_path=target,
        require_user=authenticated,
        require_admin=administrator,
        saved_query_executors=saved_query_executors,
        owner_validators=owner_validators,
        additional_routers=additional_routers,
    ).router


@dataclass(frozen=True)
class ManagementSurface:
    """Bound handlers used to render pages without another network hop."""

    router: APIRouter
    overview_api: Callable
    audit_api: Callable
    templates_api: Callable
    templates_repository_status_api: Callable
    template_seed_api: Callable
    template_validate_api: Callable
    creation_template_api: Callable
    object_api: Callable
    readiness_api: Callable
    inventory_api: Callable
    meridian_validate_api: Callable
    metrics_api: Callable
    runtime_info_api: Callable
    backups_api: Callable
    backup_receipt_api: Callable
    backups_restore_review_api: Callable


def build_management_surface(
    *,
    config_path: str,
    require_user: Callable,
    require_admin: Callable,
    saved_query_executors: Mapping[str, QueryExecutor] | None = None,
    owner_validators: dict | None = None,
    additional_routers: Sequence[APIRouter] = (),
    request_dependencies: Sequence[Callable] = (),
) -> ManagementSurface:
    """Bind the JSON endpoints once to already-authorized dependencies."""
    resolved_config_path = target_path(config_path)
    router = APIRouter(
        dependencies=[
            Depends(bind_request_target(resolved_config_path)),
            *(Depends(dependency) for dependency in request_dependencies),
        ]
    )

    @router.get("/api/admin/overview")
    async def overview_api(
        user: dict[str, Any] = Depends(require_user),
    ):
        return _overview_payload(
            config_path=resolved_config_path,
            username=str(user.get("username") or ""),
        )

    @router.get("/api/audit")
    async def audit_api(
        euid: str = "",
        changed_by: str = "",
        operation_type: str = "ALL",
        limit: int = Query(50, ge=1, le=500),
        cursor: str | None = "",
        user: dict[str, Any] = Depends(require_user),
    ):
        try:
            return jsonable_encoder(
                _audit_payload(
                    config_path=resolved_config_path,
                    user=user,
                    euid=euid,
                    changed_by=changed_by,
                    operation_type=operation_type,
                    limit=limit,
                    cursor=cursor,
                )
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/api/search")
    async def search_api(
        q: str = "",
        euid: str = "",
        tenant_id: str = "",
        relationship_type: str = "",
        name_like: str = "",
        euid_like: str = "",
        record_type: str = "all",
        category: str = "",
        type: str = "",
        subtype: str = "",
        limit: int = Query(25, ge=1, le=100),
        cursor: str = "",
        user: dict[str, Any] = Depends(require_user),
    ):
        if record_type not in SEARCH_RECORD_TYPES:
            raise HTTPException(
                status_code=400, detail=f"Invalid record_type: {record_type}"
            )
        cfg = get_db_config(config_path=resolved_config_path)
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            with conn.session_scope() as session:
                try:
                    return search_objects(
                        session,
                        service_name=cfg["client_id"],
                        q=q,
                        euid=euid,
                        tenant_id=tenant_id,
                        relationship_type=relationship_type,
                        name_like=name_like,
                        euid_like=euid_like,
                        record_type=record_type,
                        category=category,
                        type_name=type,
                        subtype=subtype,
                        limit=limit,
                        cursor=cursor,
                    )
                except (CodecError, ValueError) as exc:
                    raise HTTPException(422, str(exc)) from exc

    @router.get("/api/templates")
    def templates_api(
        category: str = "",
        user: dict[str, Any] = Depends(require_user),
    ):
        """Return active templates visible to the caller and flag truncation."""
        with get_db(resolved_config_path) as conn:
            conn.app_username = user["username"]
            with conn.session_scope() as session:
                return template_catalog(session, category=category)

    @router.get("/api/templates/repository/status")
    async def templates_repository_status_api(
        repository_pack: str,
        user: dict[str, Any] = Depends(require_admin),
    ):
        cfg = get_db_config(config_path=resolved_config_path)
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            with conn.session_scope() as session:
                try:
                    return repository_inventory(
                        session,
                        repository_pack,
                        domain_code=str(cfg["domain_code"]),
                        issuer_app_code=str(cfg["owner_repo_name"]),
                    )
                except Exception as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/templates/repository/download")
    async def templates_repository_download_api(
        euid: str = "",
        user: dict[str, Any] = Depends(require_admin),
    ):
        """Download canonical pack bytes without creating a server-side artifact."""

        cfg = get_db_config(config_path=resolved_config_path)
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            with conn.session_scope() as session:
                try:
                    content = repository_pack_bytes(
                        session,
                        domain_code=str(cfg["domain_code"]),
                        issuer_app_code=str(cfg["owner_repo_name"]),
                        template_euid=euid or None,
                    )
                except LookupError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
                except Exception as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Response(
            content=content,
            media_type="application/json",
            headers={
                "Content-Disposition": (
                    'attachment; filename="tapdb-repository-template-pack.json"'
                ),
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.post("/api/templates/repository/export")
    async def templates_repository_export_api(
        request: Request,
        user: dict[str, Any] = Depends(require_admin),
    ):
        payload = await _read_optional_json_object(request)
        cfg = get_db_config(config_path=resolved_config_path)
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            with conn.session_scope() as session:
                try:
                    return export_repository_pack(
                        session,
                        str(payload.get("repository_pack") or ""),
                        domain_code=str(cfg["domain_code"]),
                        issuer_app_code=str(cfg["owner_repo_name"]),
                        prefix_registry_path=str(cfg["prefix_ownership_registry_path"]),
                        actor=str(user.get("username") or ""),
                        issuance_profile=profile_from_config(cfg),
                        template_euid=str(payload.get("euid") or "") or None,
                    )
                except FileExistsError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                except Exception as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/templates/repository/import")
    async def templates_repository_import_api(
        request: Request,
        user: dict[str, Any] = Depends(require_admin),
    ):
        payload = await _read_optional_json_object(request)
        cfg = get_db_config(config_path=resolved_config_path)
        apply = payload.get("apply") is True
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            conn.attribution = authenticated_attribution(user, conn) if apply else None
            with conn.session_scope(commit=apply) as session:
                try:
                    return asdict(
                        import_repository_pack(
                            session,
                            str(payload.get("repository_pack") or ""),
                            domain_code=str(cfg["domain_code"]),
                            owner_repo_name=str(cfg["owner_repo_name"]),
                            domain_registry_path=str(cfg["domain_registry_path"]),
                            prefix_registry_path=str(
                                cfg["prefix_ownership_registry_path"]
                            ),
                            issuance_profile=profile_from_config(cfg),
                            execution="runtime",
                            governance_authorization=cfg.get(
                                "governance_authorization"
                            ),
                            dry_run=not apply,
                        )
                    )
                except TemplateVersionError as exc:
                    raise HTTPException(
                        409, str(exc), headers={"X-TapDB-Error": "template_version"}
                    ) from exc
                except TemplatePermissionError as exc:
                    raise HTTPException(status_code=403, detail=str(exc)) from exc
                except Exception as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/templates/seed")
    def template_seed_api(
        seed_euid: str = "",
        user: dict[str, Any] = Depends(require_admin),
    ):
        """Return an editable pack from a seed template or the issuance profile."""
        if not seed_euid:
            cfg = get_db_config(config_path=resolved_config_path)
            payload = _example_template_pack(
                instance_prefix=profile_from_config(cfg).prefix or ""
            )
            return {"payload": payload, "seed_template": None}
        with get_db(resolved_config_path) as conn:
            conn.app_username = user["username"]
            with conn.session_scope() as session:
                try:
                    return seed_template_pack(session, seed_euid=seed_euid)
                except LookupError as exc:
                    raise HTTPException(404, str(exc)) from exc
                except (CodecError, ValueError) as exc:
                    raise HTTPException(422, str(exc)) from exc

    @router.post("/api/templates/validate")
    async def template_validate_api(
        payload: dict[str, Any] = Depends(_template_request),
        user: dict[str, Any] = Depends(require_admin),
    ):
        del user
        issues = _validate_template_payload(payload)
        return {
            "valid": not any(issue.level == "error" for issue in issues),
            "issues": [jsonable_encoder(issue) for issue in issues],
        }

    @router.post("/api/templates", status_code=201)
    async def template_create_api(
        payload: RuntimeTemplatePack,
        user: dict[str, Any] = Depends(require_admin),
    ):
        try:
            cfg = get_db_config(config_path=resolved_config_path)
            governance = GovernanceContext.load(
                domain_code=str(cfg["domain_code"]),
                owner_repo_name=str(cfg["owner_repo_name"]),
                domain_registry_path=cfg["domain_registry_path"],
                prefix_ownership_registry_path=cfg["prefix_ownership_registry_path"],
                governance_authorization=cfg.get("governance_authorization"),
                issuance_profile=cfg["issuance_profile"],
            )
            profile = profile_from_config(cfg)
            with get_db(resolved_config_path) as conn:
                conn.app_username = user.get("username")
                conn.attribution = authenticated_attribution(user, conn)
                with conn.session_scope(commit=True) as session:
                    result = author_templates(
                        session,
                        payload.model_dump(),
                        governance=governance,
                        issuance_profile=profile,
                    )
            return jsonable_encoder(result)
        except TemplateVersionError as exc:
            raise HTTPException(
                409, str(exc), headers={"X-TapDB-Error": "template_version"}
            ) from exc
        except TemplateExistsError as exc:
            raise HTTPException(409, str(exc)) from exc
        except IntegrityError as exc:
            raise HTTPException(
                409, "Template coordinates already exist or violate a native constraint"
            ) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except (ValueError, KeyError, OSError, RuntimeError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.get("/api/create/{template_euid}")
    def creation_template_api(
        template_euid: str,
        user: dict[str, Any] = Depends(require_admin),
    ):
        """Read the exact template and code allowed for generic instance creation."""
        with get_db(resolved_config_path) as conn:
            conn.app_username = user["username"]
            with conn.session_scope() as session:
                try:
                    return jsonable_encoder(
                        creation_template(session, template_euid=template_euid)
                    )
                except LookupError as exc:
                    raise HTTPException(404, str(exc)) from exc
                except PermissionError as exc:
                    raise HTTPException(403, str(exc)) from exc
                except (CodecError, ValueError) as exc:
                    raise HTTPException(422, str(exc)) from exc

    @router.post("/api/create/{template_euid}", status_code=201)
    async def create_api(
        request: Request,
        template_euid: str,
        user: dict[str, Any] = Depends(require_admin),
    ):
        payload = await _read_optional_json_object(request)
        _reject_unknown_payload_fields(
            payload, allowed={"name", "properties", "create_children"}
        )
        name = payload.get("name")
        properties = payload.get("properties")
        create_children = payload.get("create_children")
        if not isinstance(name, str) or not name.strip() or name != name.strip():
            raise HTTPException(422, "name must be nonblank exact text")
        if not isinstance(properties, dict):
            raise HTTPException(422, "properties must be a JSON object")
        if type(create_children) is not bool:
            raise HTTPException(422, "create_children must be an explicit boolean")
        cfg = get_db_config(config_path=resolved_config_path)
        try:
            with get_db(resolved_config_path) as conn:
                conn.app_username = user.get("username")
                conn.attribution = authenticated_attribution(user, conn)
                with conn.session_scope(commit=True) as session:
                    result = _create_instance_from_template(
                        session,
                        cfg=cfg,
                        template_euid=template_euid,
                        name=name,
                        properties=properties,
                        create_children=create_children,
                    )
            return jsonable_encoder(result)
        except TemplateVersionError as exc:
            raise HTTPException(
                409, str(exc), headers={"X-TapDB-Error": "template_version"}
            ) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(422, str(exc)) from exc
        except IntegrityError as exc:
            raise HTTPException(
                409,
                "Instance creation violates a native identity or lineage constraint",
            ) from exc

    @router.get("/api/graph")
    def graph_api(
        start_euid: str = "",
        depth: int = Query(4, ge=0, le=10),
        max_nodes: int = Query(200, ge=1, le=1_000),
        max_edges: int = Query(500, ge=1, le=5_000),
        user: dict[str, Any] = Depends(require_user),
    ):
        cfg = get_db_config(config_path=resolved_config_path)
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            with conn.session_scope(
                isolation_level="REPEATABLE READ", read_only=True
            ) as session:
                try:
                    return read_graph(
                        session,
                        service_id=cfg["client_id"],
                        start_euid=start_euid,
                        depth=depth,
                        max_nodes=max_nodes,
                        max_edges=max_edges,
                        tenant_scope=configured_graph_tenant_scope(cfg),
                    )
                except LookupError as exc:
                    raise HTTPException(404, str(exc)) from exc
                except (CodecError, ValueError) as exc:
                    raise HTTPException(422, str(exc)) from exc

    @router.get("/api/object/{euid}/graph")
    def object_graph_api(
        euid: str,
        depth: int = Query(4, ge=0, le=10),
        user: dict[str, Any] = Depends(require_user),
    ):
        return graph_api(
            start_euid=euid, depth=depth, max_nodes=1_000, max_edges=500, user=user
        )

    @router.get("/api/object/{euid}")
    async def object_api(
        euid: str,
        relationship_limit: int = Query(25, ge=1, le=100),
        children_after: int = Query(0, ge=0),
        parents_after: int = Query(0, ge=0),
        user: dict[str, Any] = Depends(require_user),
    ):
        """Page active lineages by exclusive UID. References follow the children page."""
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            with conn.session_scope() as session:
                try:
                    context = _object_detail_context(
                        session,
                        euid,
                        relationship_limit=relationship_limit,
                        children_after=children_after,
                        parents_after=parents_after,
                    )
                    is_admin = str(user.get("role") or "").strip().lower() == "admin"
                    context["audit_rows"] = gui_admin.object_audit(
                        session,
                        euid,
                        is_admin=is_admin,
                        initiator=None
                        if is_admin
                        else authenticated_attribution(user, conn),
                    )
                    return jsonable_encoder(context)
                except (CodecError, ValueError) as exc:
                    raise HTTPException(422, str(exc)) from exc

    @router.patch("/api/objects/{euid}")
    async def governed_object_update_api(
        request: Request,
        euid: str,
        user: dict[str, Any] = Depends(require_admin),
    ):
        payload = await _read_optional_json_object(request)
        _reject_unknown_payload_fields(
            payload,
            allowed={"changes", "apply", "expected_revision", "reason"},
        )
        changes = payload.get("changes")
        if not isinstance(changes, dict):
            raise HTTPException(status_code=400, detail="changes must be an object")
        apply = payload.get("apply") is True
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            if apply:
                try:
                    conn.attribution = authenticated_attribution(
                        user, conn, reason=payload.get("reason")
                    )
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from exc
            with conn.session_scope(commit=apply) as session:
                try:
                    return update_object(
                        session,
                        ObjectSelector(euid=euid),
                        changes,
                        actor=str(user.get("username") or ""),
                        dry_run=not apply,
                        expected_revision=payload.get("expected_revision"),
                    )
                except LookupError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
                except RevisionConflict as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                except PermissionError as exc:
                    raise HTTPException(status_code=403, detail=str(exc)) from exc
                except Exception as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/objects/{euid}")
    async def governed_object_delete_api(
        euid: str,
        apply: bool = False,
        expected_revision: int | None = None,
        user: dict[str, Any] = Depends(require_admin),
    ):
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            conn.attribution = authenticated_attribution(user, conn) if apply else None
            with conn.session_scope(commit=apply) as session:
                try:
                    return soft_delete_object(
                        session,
                        ObjectSelector(euid=euid),
                        actor=str(user.get("username") or ""),
                        dry_run=not apply,
                        expected_revision=expected_revision,
                    )
                except LookupError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
                except RevisionConflict as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                except PermissionError as exc:
                    raise HTTPException(status_code=403, detail=str(exc)) from exc
                except Exception as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/object/{euid}/editor-data")
    async def object_editor_data_api(
        euid: str,
        user: dict[str, Any] = Depends(require_user),
    ):
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            with conn.session_scope() as session:
                try:
                    return jsonable_encoder(editor_data_for_object(session, euid))
                except LookupError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/api/object/{euid}/assess")
    async def object_assess_api(
        request: Request,
        euid: str,
        user: dict[str, Any] = Depends(require_user),
    ):
        payload = await _read_optional_json_object(request)
        context = (
            payload.get("context") if isinstance(payload.get("context"), dict) else {}
        )
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            with conn.session_scope() as session:
                try:
                    assessment = assess_object(
                        session,
                        euid,
                        validator_ref=str(payload.get("validator_ref") or ""),
                        context=context,
                    )
                except LookupError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
        return jsonable_encoder(assessment.to_dict())

    @router.post("/api/object/{euid}/revalidate")
    async def object_revalidate_api(
        request: Request,
        euid: str,
        user: dict[str, Any] = Depends(require_user),
    ):
        payload = await _read_optional_json_object(request)
        context = (
            payload.get("context") if isinstance(payload.get("context"), dict) else {}
        )
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            with conn.session_scope() as session:
                try:
                    assessment = assess_object(
                        session,
                        euid,
                        validator_ref=str(payload.get("validator_ref") or ""),
                        context={**context, "operation": "revalidate"},
                    )
                except LookupError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
        return jsonable_encoder(
            {"revalidated": True, "assessment": assessment.to_dict()}
        )

    @router.get("/api/object/{euid}/repair-recommendations")
    async def object_repair_recommendations_api(
        euid: str,
        user: dict[str, Any] = Depends(require_user),
    ):
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            with conn.session_scope() as session:
                try:
                    assessment = assess_object(session, euid)
                except LookupError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
        return jsonable_encoder(
            {
                "subject_ref": assessment.subject_ref,
                "validator_ref": assessment.validator_ref,
                "repair_recommendations": [
                    recommendation.__dict__
                    for recommendation in assessment.repair_recommendations
                ],
                "subject_mutated": False,
            }
        )

    @router.post("/api/object/{euid}/repairs")
    async def create_repair_api(
        request: Request,
        euid: str,
        user: dict[str, Any] = Depends(require_admin),
    ):
        payload = await _read_optional_json_object(request)
        _reject_immutable_object_fields(payload)
        _reject_unknown_payload_fields(
            payload, allowed={"apply", "reason", "repair_payload"}
        )
        repair_payload = payload.get("repair_payload")
        if not isinstance(repair_payload, dict):
            raise HTTPException(
                status_code=400, detail="repair_payload must be a JSON object"
            )
        cfg = get_db_config(config_path=resolved_config_path)
        apply = payload.get("apply") is True
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            conn.attribution = authenticated_attribution(user, conn) if apply else None
            with conn.session_scope(commit=apply) as session:
                return jsonable_encoder(
                    _create_object_repair(
                        session,
                        cfg=cfg,
                        euid=euid,
                        actor=str(user.get("username") or ""),
                        reason=str(payload.get("reason") or ""),
                        repair_payload=repair_payload,
                        dry_run=not apply,
                    )
                )

    @router.post("/api/object/{euid}/name")
    async def edit_name_api(
        request: Request,
        euid: str,
        user: dict[str, Any] = Depends(require_admin),
    ):
        payload = await _read_optional_json_object(request)
        _reject_immutable_object_fields(payload)
        _reject_unknown_payload_fields(
            payload, allowed={"apply", "name", "expected_revision"}
        )
        apply = payload.get("apply") is True
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            conn.attribution = authenticated_attribution(user, conn) if apply else None
            with conn.session_scope(commit=apply) as session:
                return jsonable_encoder(
                    _update_object_name(
                        session,
                        euid=euid,
                        name=str(payload.get("name") or ""),
                        actor=str(user.get("username") or ""),
                        expected_revision=payload.get("expected_revision"),
                        dry_run=not apply,
                    )
                )

    @router.post("/api/object/{euid}/edit-json")
    async def edit_json_api(
        request: Request,
        euid: str,
        user: dict[str, Any] = Depends(require_admin),
    ):
        payload = await _read_optional_json_object(request)
        _reject_unknown_payload_fields(
            payload,
            allowed={"apply", "json_addl", "reason", "expected_revision"},
        )
        json_addl = payload.get("json_addl")
        if not isinstance(json_addl, dict):
            raise HTTPException(422, "json_addl must be a JSON object")
        reason = payload.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise HTTPException(422, "A reason is required for the JSON change")
        apply = payload.get("apply") is True
        try:
            with get_db(resolved_config_path) as conn:
                conn.app_username = user.get("username")
                conn.attribution = (
                    authenticated_attribution(user, conn, reason=reason)
                    if apply
                    else None
                )
                with conn.session_scope(commit=apply) as session:
                    result = update_object(
                        session,
                        ObjectSelector(euid=euid),
                        {"json_addl": json_addl},
                        actor=str(user.get("username") or ""),
                        dry_run=not apply,
                        expected_revision=payload.get("expected_revision"),
                    )
            return jsonable_encoder(result)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except RevisionConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/api/object/{euid}/status")
    async def edit_status_api(
        request: Request,
        euid: str,
        user: dict[str, Any] = Depends(require_admin),
    ):
        payload = await _read_optional_json_object(request)
        _reject_immutable_object_fields(payload)
        _reject_unknown_payload_fields(
            payload, allowed={"apply", "bstatus", "expected_revision"}
        )
        apply = payload.get("apply") is True
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            conn.attribution = authenticated_attribution(user, conn) if apply else None
            with conn.session_scope(commit=apply) as session:
                return jsonable_encoder(
                    _update_object_status(
                        session,
                        euid=euid,
                        bstatus=str(payload.get("bstatus") or ""),
                        actor=str(user.get("username") or ""),
                        expected_revision=payload.get("expected_revision"),
                        dry_run=not apply,
                    )
                )

    @router.post("/api/object/{euid}/lineage")
    async def add_lineage_api(
        request: Request,
        euid: str,
        user: dict[str, Any] = Depends(require_admin),
    ):
        payload = await _read_optional_json_object(request)
        _reject_unknown_payload_fields(
            payload,
            allowed={
                "related_euid",
                "expected_revision",
                "related_expected_revision",
                "direction",
                "relationship_type",
                "v0_edge",
            },
        )
        if "v0_edge" in payload and not isinstance(payload["v0_edge"], dict):
            raise HTTPException(422, "v0_edge must be an object when supplied")
        with get_db(resolved_config_path) as conn:
            conn.app_username = user.get("username")
            conn.attribution = authenticated_attribution(user, conn)
            with conn.session_scope(commit=True) as session:
                try:
                    result = add_object_lineage(
                        session,
                        euid=euid,
                        related_euid=payload.get("related_euid"),
                        expected_revision=payload.get("expected_revision"),
                        related_expected_revision=payload.get(
                            "related_expected_revision"
                        ),
                        direction=payload.get("direction"),
                        relationship_type=payload.get("relationship_type"),
                        v0_edge=payload.get("v0_edge"),
                    )
                    return jsonable_encoder(result)
                except LineageInputError as exc:
                    raise HTTPException(422, str(exc)) from exc
                except LookupError as exc:
                    raise HTTPException(404, str(exc)) from exc
                except PermissionError as exc:
                    raise HTTPException(403, str(exc)) from exc
                except RevisionConflict as exc:
                    raise HTTPException(409, str(exc)) from exc
                except IntegrityError as exc:
                    raise HTTPException(
                        409, "Lineage already exists or violates a DB constraint"
                    ) from exc
                except (CodecError, ValueError) as exc:
                    raise HTTPException(400, str(exc)) from exc

    @router.get("/api/admin/readiness")
    async def readiness_api(
        user: dict[str, Any] = Depends(require_admin),
    ):
        return jsonable_encoder(
            _readiness_payload(
                config_path=resolved_config_path, username=user["username"]
            )
        )

    @router.get("/api/admin/inventory")
    async def inventory_api(
        user: dict[str, Any] = Depends(require_admin),
    ):
        try:
            return _inventory_payload(
                config_path=resolved_config_path,
                username=str(user.get("username") or ""),
            )
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @router.get("/api/admin/meridian/validate")
    async def meridian_validate_api(
        euid: str = "",
        prefix: str = "",
        spec_version: str = "",
        user: dict[str, Any] = Depends(require_admin),
    ):
        del user
        validation = _meridian_validation_payload(
            config_path=resolved_config_path,
            euid=euid,
            prefix=prefix,
            spec_version=spec_version,
        )
        governance = validation.pop("governance")
        # The registry context itself contains non-public authorization data.
        return jsonable_encoder(
            {
                **validation,
                "owner_repo_name": governance.owner_repo_name,
                "domain_registry_path": governance.domain_registry_path,
                "prefix_ownership_registry_path": governance.prefix_ownership_registry_path,
            }
        )

    @router.get("/api/admin/metrics")
    async def metrics_api(
        limit: int = Query(5000, ge=1, le=50000),
        user: dict[str, Any] = Depends(require_admin),
    ):
        del user
        return jsonable_encoder(
            build_metrics_page_context(
                "target", limit=limit, config_path=resolved_config_path
            )
        )

    @router.get("/api/admin/runtime")
    async def runtime_info_api(
        user: dict[str, Any] = Depends(require_admin),
    ):
        del user
        from daylily_tapdb.runtime_info import build_runtime_info

        return build_runtime_info(
            config_path=resolved_config_path,
            resolved_config=get_db_config(config_path=resolved_config_path),
        )

    def _backup_env():
        from daylily_tapdb.cli.db_config import get_backup_settings

        try:
            return (
                get_db_config(config_path=resolved_config_path),
                get_backup_settings(config_path=resolved_config_path),
            )
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "backup_unavailable",
                    "message": f"Cannot resolve TapDB backup configuration: {exc}",
                },
            ) from exc

    def _validated_backup_ref(ref: str) -> str:
        """Validate a backup reference from the URL, or 400.

        Delegates to the shared validator so GUI HTML and JSON cannot disagree
        about what a valid reference is.
        """
        from daylily_tapdb.backup.views import validate_backup_ref

        try:
            return validate_backup_ref(ref)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid_backup_ref") from exc

    @router.get("/api/admin/backups")
    def backups_api(
        backup_class: str | None = Query(None, alias="class"),
        limit: int | None = Query(None, ge=0, le=1_000),
        user: dict[str, Any] = Depends(require_admin),
    ):
        del user
        from admin import backups as backups_api

        cfg, settings = _backup_env()
        return jsonable_encoder(
            backups_api.list_payload(
                cfg,
                settings,
                backup_class=backup_class,
                limit=limit,
            )
        )

    @router.get("/api/admin/backups/receipts/{receipt_id}")
    def backup_receipt_api(
        receipt_id: str,
        user: dict[str, Any] = Depends(require_admin),
    ):
        """Read one persisted backup service receipt, including its recorded checks."""
        _cfg, settings = _backup_env()
        try:
            return gui_admin.backup_receipt(settings, receipt_id)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, "invalid_backup_ref") from exc

    @router.get("/api/admin/backups/status")
    def backups_status_api(
        user: dict[str, Any] = Depends(require_admin),
    ):
        del user
        from daylily_tapdb.backup import views as backup_views

        cfg, settings = _backup_env()
        return jsonable_encoder(backup_views.status_context(cfg, settings))

    @router.get("/api/admin/backups/health")
    def backups_health_api(
        user: dict[str, Any] = Depends(require_admin),
    ):
        """Return the same recovery-health verdict as the backup CLI."""
        del user
        from admin import backups as backups_api

        cfg, settings = _backup_env()
        return jsonable_encoder(backups_api.health_payload(cfg, settings))

    @router.get("/api/admin/backups/plan")
    def backups_plan_api(
        backup_class: str | None = Query(None, alias="class"),
        strict: bool = Query(False),
        user: dict[str, Any] = Depends(require_admin),
    ):
        """Preview a backup without writing an artifact or receipt."""
        del user
        from admin import backups as backups_api

        cfg, settings = _backup_env()
        return jsonable_encoder(
            backups_api.plan_payload(
                cfg,
                settings,
                backup_class=backup_class,
                strict=strict,
            )
        )

    @router.post("/api/admin/backups", status_code=201)
    def backups_create_api(
        request: Request,
        user: dict[str, Any] = Depends(require_admin),
        body: dict[str, Any] = Depends(_read_optional_json_object),
    ):
        """Create a backup through the backup service."""
        del user
        from admin import backups as backups_api

        cfg, settings = _backup_env()
        return jsonable_encoder(
            backups_api.create_payload(
                cfg,
                settings,
                body=body,
                actor=backups_api.api_actor(request),
            )
        )

    @router.post("/api/admin/backups/{ref}/verify")
    def backups_verify_api(
        request: Request,
        ref: str,
        user: dict[str, Any] = Depends(require_admin),
        body: dict[str, Any] = Depends(_read_optional_json_object),
    ):
        """Verify one backup and return its complete evidence payload."""
        del user
        from admin import backups as backups_api

        cfg, settings = _backup_env()
        return jsonable_encoder(
            backups_api.verify_payload(
                cfg,
                settings,
                ref=ref,
                level=str(body.get("level") or "deep"),
                actor=backups_api.api_actor(request),
            )
        )

    @router.post("/api/admin/backups/{ref}/restore/stage")
    def backups_restore_stage_api(
        request: Request,
        ref: str,
        user: dict[str, Any] = Depends(require_admin),
        body: dict[str, Any] = Depends(_read_optional_json_object),
    ):
        """Stage a restore and return the fingerprint; never mutates the target."""
        del user
        from admin import backups as backups_api

        cfg, settings = _backup_env()
        return jsonable_encoder(
            backups_api.stage_payload(
                cfg,
                settings,
                ref=ref,
                body=body,
            )
        )

    @router.post("/api/admin/backups/{ref}/restore/apply")
    def backups_restore_apply_api(
        request: Request,
        ref: str,
        user: dict[str, Any] = Depends(require_admin),
        body: dict[str, Any] = Depends(_read_optional_json_object),
    ):
        """Apply an exactly staged restore through the shared recovery view."""
        del user
        from admin import backups as backups_api

        cfg, settings = _backup_env()
        return jsonable_encoder(
            backups_api.apply_payload(
                cfg,
                settings,
                ref=ref,
                body=body,
                actor=backups_api.api_actor(request),
            )
        )

    @router.post("/api/admin/backups/{ref}/rehearse")
    def backups_rehearse_api(
        request: Request,
        ref: str,
        user: dict[str, Any] = Depends(require_admin),
        body: dict[str, Any] = Depends(_read_optional_json_object),
    ):
        """Rehearse a restore into a throwaway target and return receipts."""
        del user
        from admin import backups as backups_api

        cfg, settings = _backup_env()
        return jsonable_encoder(
            backups_api.rehearse_payload(
                cfg,
                settings,
                ref=ref,
                body=body,
                actor=backups_api.api_actor(request),
            )
        )

    @router.get("/api/admin/backups/{ref}/restore")
    def backups_restore_review_api(
        ref: str,
        mode: str = "isolated",
        user: dict[str, Any] = Depends(require_admin),
    ):
        del user
        from daylily_tapdb.backup import verify as backup_verify
        from daylily_tapdb.backup import views as backup_views

        cfg, settings = _backup_env()
        return jsonable_encoder(
            backup_views.restore_review_context(
                cfg,
                settings,
                backup_id=_validated_backup_ref(ref),
                options=backup_verify.RestoreOptions(mode=mode or "isolated"),
            )
        )

    router.include_router(
        saved_queries_router(
            config_path=resolved_config_path,
            require_user=require_user,
            executors=saved_query_executors,
        )
    )
    router.include_router(
        integrity_router(
            config_path=resolved_config_path,
            require_user=require_user,
            require_admin=require_admin,
            owner_validators=owner_validators,
        )
    )
    for additional in additional_routers:
        router.include_router(additional, dependencies=[Depends(require_user)])
    return ManagementSurface(
        router=router,
        overview_api=overview_api,
        audit_api=audit_api,
        templates_api=templates_api,
        templates_repository_status_api=templates_repository_status_api,
        template_seed_api=template_seed_api,
        template_validate_api=template_validate_api,
        creation_template_api=creation_template_api,
        object_api=object_api,
        readiness_api=readiness_api,
        inventory_api=inventory_api,
        meridian_validate_api=meridian_validate_api,
        metrics_api=metrics_api,
        runtime_info_api=runtime_info_api,
        backups_api=backups_api,
        backup_receipt_api=backup_receipt_api,
        backups_restore_review_api=backups_restore_review_api,
    )
