"""Authenticated, service-configured correction endpoint for local input assertions."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from daylily_tapdb.factory import TemplateVersionError
from daylily_tapdb.revisions import RevisionConflict
from daylily_tapdb.services.assertion_corrections import (
    InputRule,
    Replacement,
    replace_input,
)


@dataclass(frozen=True)
class CorrectionContext:
    rule: InputRule
    session_for: Callable[[str, str], AbstractContextManager[Session]]
    authorize: Callable[[Session, Replacement], bool]
    owner_validators: dict | None = None


def corrections_router(*, context_dependency: Callable) -> APIRouter:
    router = APIRouter(prefix="/api/corrections/v1", tags=["Input correction"])
    context_arg = Annotated[CorrectionContext, Depends(context_dependency)]

    @router.post("/replace-input")
    def replace(body: Replacement, context: context_arg):
        try:
            with context.session_for(body.operation_id, body.reason) as session:
                return replace_input(
                    session,
                    body,
                    rule=context.rule,
                    authorize=context.authorize,
                    owner_validators=context.owner_validators,
                )
        except PermissionError:
            raise HTTPException(403, "correction is not permitted") from None
        except LookupError:
            raise HTTPException(404, "correction subject unavailable") from None
        except RevisionConflict as exc:
            raise HTTPException(409, str(exc)) from None
        except TemplateVersionError as exc:
            raise HTTPException(
                409, str(exc), headers={"X-TapDB-Error": "template_version"}
            ) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    return router
