"""Read-only reverse reference pages under the mounted DAG owner's authority."""

from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException

from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.dag_contract import DagV2Manifest
from daylily_tapdb.security_context import configured_graph_tenant_scope
from daylily_tapdb.services.combined_search import StaleTraversalError
from daylily_tapdb.services.federation_reverse import (
    ReverseReferenceRequest,
    reverse_references,
)

from . import runtime


def reverse_reference_router(
    *,
    config_path: str,
    manifest: DagV2Manifest,
    auth_dependency: Callable[..., Any],
    actor_from_auth: Callable[[Any], str],
) -> APIRouter:
    router = APIRouter()

    @router.post("/api/dag/federation/v1/reverse")
    def reverse(
        query: ReverseReferenceRequest,
        authenticated: Any = Depends(auth_dependency),
    ) -> dict[str, Any]:
        actor = actor_from_auth(authenticated)
        if query.limit > manifest.limits.max_search_page_size:
            raise HTTPException(status_code=422, detail="limit_exceeds_service_limit")
        with runtime.get_db(config_path) as conn:
            conn.app_username = actor
            with conn.session_scope(
                isolation_level="REPEATABLE READ", read_only=True
            ) as session:
                try:
                    return reverse_references(
                        session,
                        request=query,
                        service_name=manifest.service_id,
                        principal=actor,
                        tenant_scope=configured_graph_tenant_scope(
                            get_db_config(config_path=config_path)
                        ),
                    )
                except StaleTraversalError as exc:
                    raise HTTPException(
                        status_code=409, detail="stale_traversal"
                    ) from exc
                except ValueError as exc:
                    raise HTTPException(
                        status_code=422, detail="invalid_reverse_request"
                    ) from exc

    return router
