"""Independent FastAPI routes. Hosts bind a fresh IngestionService per caller."""

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from daylily_tapdb.factory import TemplateVersionError
from daylily_tapdb.ingestion.contracts import IngestionError
from daylily_tapdb.ingestion.service import IngestionService
from daylily_tapdb.revisions import RevisionConflict


class Operation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    operation_id: str = Field(min_length=1, max_length=256)


class Configure(Operation):
    name: str
    namespace: str
    kind: str
    value: str
    json_addl: dict[str, JsonValue]


class Preview(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expected_revision: int = Field(ge=0)


class Apply(Operation):
    expected_revision: int = Field(ge=0)


class Revise(Apply):
    json_addl: dict[str, JsonValue]


def _call(method, *args, **kwargs):
    try:
        return method(*args, **kwargs)
    except PermissionError:
        raise HTTPException(403, "import is not permitted") from None
    except TemplateVersionError as exc:
        raise HTTPException(
            409, str(exc), headers={"X-TapDB-Error": "template_version"}
        ) from None
    except RevisionConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except LookupError:
        raise HTTPException(404, "import resource is unavailable") from None
    except IngestionError as exc:
        raise HTTPException(422, str(exc)) from None
    except ValueError:
        raise HTTPException(
            422, "invalid import definition or native constraint"
        ) from None


def ingestion_router(*, service_dependency: Callable) -> APIRouter:
    router = APIRouter(prefix="/api/ingestion/v1", tags=["Source ingestion"])
    service_arg = Annotated[IngestionService, Depends(service_dependency)]

    @router.get("/schemas/{source_type}")
    def schema(source_type: str, service: service_arg):
        return _call(service.schema, source_type)

    @router.post("/adapters")
    def configure(body: Configure, service: service_arg):
        return _call(service.configure, **body.model_dump())

    @router.get("/adapters/{euid}")
    def definition(euid: str, service: service_arg):
        return _call(service.definition, euid)

    @router.put("/adapters/{euid}")
    def revise(euid: str, body: Revise, service: service_arg):
        return _call(service.revise, euid, **body.model_dump())

    @router.post("/adapters/{euid}/preview")
    def preview(euid: str, body: Preview, service: service_arg):
        return _call(service.preview, euid, **body.model_dump())

    @router.post("/adapters/{euid}/apply")
    def apply(euid: str, body: Apply, service: service_arg):
        return _call(service.apply, euid, **body.model_dump())

    @router.get("/receipts/{operation_id}")
    def receipt(operation_id: str, service: service_arg):
        return _call(service.receipt, operation_id)

    return router
