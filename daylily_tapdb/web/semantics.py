"""Mount service-defined semantic reads without a GUI or a browser session."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from daylily_tapdb.semantics import (
    ExplainQuery,
    SemanticIncompleteError,
    SemanticQuery,
    SemanticRegistry,
    SemanticVisibility,
    describe,
    explain,
    related,
)


def semantic_router(
    *,
    registry: SemanticRegistry,
    session_dependency: Callable,
    visibility_dependency: Callable,
    tenant_scope: frozenset[str | None] | None,
) -> APIRouter:
    """Supply authenticated, owner-authorized dependencies for all three reads.

    The session dependency must open a scoped read-only repeatable-read
    transaction. The visibility dependency must authorize semantic access
    and bind the calling principal's row policies.
    """
    router = APIRouter(prefix="/api/semantics/v1", tags=["semantic queries"])

    @router.get("/describe")
    def describe_rules(
        session: Session = Depends(session_dependency),
        visibility: SemanticVisibility = Depends(visibility_dependency),
    ) -> dict:
        return describe(registry)

    def read(operation, query, session, visibility):
        try:
            return operation(
                session,
                query,
                registry=registry,
                tenant_scope=tenant_scope,
                visibility=visibility,
            )
        except SemanticIncompleteError as exc:
            raise HTTPException(
                409, detail={"code": "incomplete_coverage", "meta": exc.meta}
            ) from exc
        except LookupError as exc:
            raise HTTPException(404, detail="semantic_root_not_found") from exc
        except PermissionError as exc:
            raise HTTPException(403, detail="semantic_access_denied") from exc
        except ValueError as exc:
            raise HTTPException(422, detail="invalid_semantic_query") from exc

    @router.post("/related")
    def query_related(
        query: SemanticQuery,
        session: Session = Depends(session_dependency),
        visibility: SemanticVisibility = Depends(visibility_dependency),
    ) -> dict:
        return read(related, query, session, visibility)

    @router.post("/explain")
    def query_explanation(
        query: ExplainQuery,
        session: Session = Depends(session_dependency),
        visibility: SemanticVisibility = Depends(visibility_dependency),
    ) -> dict:
        return read(explain, query, session, visibility)

    return router
