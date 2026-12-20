"""Authenticated management API; native services own all integrity behavior."""

from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException
from fastapi.encoders import jsonable_encoder

from daylily_tapdb.revisions import RevisionConflict
from daylily_tapdb.services.integrity_operations import (
    READ_OPERATIONS,
    WRITE_OPERATIONS,
    execute_integrity_operation,
)
from daylily_tapdb.factory import TemplateVersionError
from daylily_tapdb.web.principal import authenticated_attribution, bind_request_target
from daylily_tapdb.web.runtime import get_db


def integrity_router(
    *,
    config_path: str,
    require_user: Callable,
    require_admin: Callable,
    owner_validators: dict | None = None,
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(bind_request_target(config_path))])

    def execute(operation, payload, user, writing):
        allowed = WRITE_OPERATIONS if writing else READ_OPERATIONS
        if operation not in allowed:
            raise HTTPException(404, "unknown operation for this read/write surface")
        try:
            with get_db(config_path) as conn:
                conn.app_username = user["username"]
                if writing:
                    conn.attribution = authenticated_attribution(
                        user,
                        conn,
                        operation_id=payload.get("operation_id"),
                        reason=payload.get("reason"),
                    )
                if operation == "audit" and user.get("role") != "admin":
                    actor = authenticated_attribution(user, conn)
                    payload = {
                        **payload,
                        "actor_issuer": actor.actor_issuer,
                        "actor_subject": actor.actor_subject,
                    }
                with conn.session_scope(commit=writing) as session:
                    result = execute_integrity_operation(
                        session, operation, payload, owner_validators=owner_validators
                    )
                return jsonable_encoder(result)
        except TemplateVersionError as exc:
            raise HTTPException(
                409, str(exc), headers={"X-TapDB-Error": "template_version"}
            ) from exc
        except RevisionConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except (ValueError, TypeError, KeyError) as exc:
            raise HTTPException(422, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc

    @router.post("/api/integrity/read/{operation}")
    def read(operation: str, payload: dict[str, Any], user=Depends(require_user)):
        # POST carries bounded query specifications; this endpoint never writes.
        return execute(operation, payload, user, False)

    @router.post("/api/integrity/write/{operation}")
    def write(operation: str, payload: dict[str, Any], user=Depends(require_admin)):
        return execute(operation, payload, user, True)

    return router
