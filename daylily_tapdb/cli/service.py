"""Service-owned saved definitions and runtime template authoring."""

import json
from enum import Enum
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlencode

import typer
from pydantic import ValidationError

from daylily_tapdb.cli.output import dry_run_requested, emit_document
from daylily_tapdb.cli.remote import ServiceEndpoint
from daylily_tapdb.euid import exact_euid_key
from daylily_tapdb.factory import TemplateVersionError

service_app = typer.Typer(help="Authenticated host API operations")


class DefinitionKind(str, Enum):
    query = "query"
    view = "view"

    @property
    def collection(self) -> str:
        return (
            "/api/saved-queries" if self is DefinitionKind.query else "/api/dag-views"
        )

    def member(self, euid: str) -> str:
        return f"{self.collection}/{_segment(exact_euid_key(euid))}"


def _segment(value: str) -> str:
    if not value or value in (".", "..") or any(c in value for c in "/\\%?#"):
        raise typer.BadParameter("Expected a single identifier")
    return quote(value, safe="")


Endpoint = Annotated[
    Path,
    typer.Option(
        "--endpoint", exists=True, dir_okay=False, help="Service endpoint JSON"
    ),
]
Request = Annotated[
    Path,
    typer.Option("--request", exists=True, dir_okay=False, help="API request JSON"),
]
Kind = Annotated[DefinitionKind, typer.Option("--kind")]
Key = Annotated[str, typer.Option("--euid")]
Apply = Annotated[bool, typer.Option("--apply", help="Submit this write")]


def _call(
    endpoint: Path,
    method: str,
    path: str,
    request: Path | None = None,
    *,
    apply: bool | None = None,
) -> None:
    if apply is not None and (not apply or dry_run_requested()):
        raise typer.BadParameter("Service writes require --apply without --dry-run")
    try:
        target = ServiceEndpoint.model_validate_json(endpoint.read_bytes())
    except ValidationError as exc:
        raise typer.BadParameter("Invalid --endpoint service configuration") from exc
    payload = None
    if request is not None:
        try:
            payload = json.loads(request.read_bytes())
        except (ValueError, UnicodeError) as exc:
            raise typer.BadParameter("Invalid --request JSON") from exc
        if not isinstance(payload, dict):
            raise typer.BadParameter("--request must contain a JSON object")
    try:
        result = target.request(method, path, payload)
    except TemplateVersionError as exc:
        raise typer.BadParameter(str(exc)) from exc
    emit_document(result)


@service_app.command("executors")
def executors(endpoint: Endpoint) -> None:
    """Read the host's executor, parameter and definition schemas."""
    _call(endpoint, "GET", "/api/saved-query-executors")


@service_app.command("list")
def list_definitions(
    endpoint: Endpoint,
    kind: Kind,
    limit: Annotated[int, typer.Option(min=1, max=100)] = 25,
    after_uid: Annotated[int, typer.Option(min=0)] = 0,
) -> None:
    """List saved definitions visible to the authenticated tenant."""
    _call(endpoint, "GET", f"{kind.collection}?limit={limit}&after_uid={after_uid}")


@service_app.command("get")
def get_definition(endpoint: Endpoint, kind: Kind, euid: Key) -> None:
    """Read a definition and its native relationship identities."""
    _call(endpoint, "GET", kind.member(euid))


@service_app.command("revision")
def revision(
    endpoint: Endpoint,
    kind: Kind,
    euid: Key,
    revision: Annotated[int, typer.Option("--revision", min=0)],
    epoch: Annotated[str | None, typer.Option("--epoch")] = None,
) -> None:
    """Read a historical definition in the specified epoch."""
    path = f"{kind.member(euid)}/revisions/{revision}"
    if epoch is not None:
        path += "?" + urlencode({"epoch": epoch})
    _call(endpoint, "GET", path)


@service_app.command("run")
def run_definition(endpoint: Endpoint, kind: Kind, euid: Key, request: Request) -> None:
    """Execute a saved query or its bound view at the requested revisions."""
    _call(endpoint, "POST", f"{kind.member(euid)}/run", request)


@service_app.command("create")
def create_definition(
    endpoint: Endpoint, kind: Kind, request: Request, apply: Apply = False
) -> None:
    """Create a saved query or DAG view under the authenticated creator."""
    _call(endpoint, "POST", kind.collection, request, apply=apply)


@service_app.command("edit")
def edit_definition(
    endpoint: Endpoint, kind: Kind, euid: Key, request: Request, apply: Apply = False
) -> None:
    """Replace a definition at its observed revision."""
    _call(endpoint, "PUT", kind.member(euid), request, apply=apply)


@service_app.command("delete")
def delete_definition(
    endpoint: Endpoint, kind: Kind, euid: Key, request: Request, apply: Apply = False
) -> None:
    """Soft-delete a saved definition at its observed revision."""
    _call(endpoint, "DELETE", kind.member(euid), request, apply=apply)


@service_app.command("variant")
def variant(
    endpoint: Endpoint, kind: Kind, euid: Key, request: Request, apply: Apply = False
) -> None:
    """Create an independently owned variant of a saved definition."""
    _call(endpoint, "POST", f"{kind.member(euid)}/variants", request, apply=apply)


@service_app.command("bind")
def bind(endpoint: Endpoint, euid: Key, request: Request, apply: Apply = False) -> None:
    """Bind or unbind a query using the observed DAG view revision."""
    _call(
        endpoint,
        "PUT",
        f"{DefinitionKind.view.member(euid)}/query",
        request,
        apply=apply,
    )


@service_app.command("template-validate")
def template_validate(endpoint: Endpoint, request: Request) -> None:
    """Validate a runtime template pack and return the host's issue report."""
    _call(endpoint, "POST", "/api/templates/validate", request)


@service_app.command("template-create")
def template_create(endpoint: Endpoint, request: Request, apply: Apply = False) -> None:
    """Submit a runtime template pack under the host's admin policy."""
    _call(endpoint, "POST", "/api/templates", request, apply=apply)


@service_app.command("audit")
def audit(
    endpoint: Endpoint,
    cursor: str = "",
    limit: Annotated[int, typer.Option(min=1, max=500)] = 50,
    euid: str = "",
    changed_by: str = "",
    operation_type: str = "ALL",
) -> None:
    """Page the audit trail visible to the caller."""
    params = urlencode(
        dict(
            cursor=cursor,
            limit=limit,
            euid=euid,
            changed_by=changed_by,
            operation_type=operation_type,
        )
    )
    _call(endpoint, "GET", f"/api/audit?{params}")


@service_app.command("overview")
def overview(endpoint: Endpoint) -> None:
    """Count active records in caller scope."""
    _call(endpoint, "GET", "/api/admin/overview")


@service_app.command("inventory")
def inventory(endpoint: Endpoint) -> None:
    """Return the live schema inventory for an administrator."""
    _call(endpoint, "GET", "/api/admin/inventory")


@service_app.command("backup-receipt")
def backup_receipt(
    endpoint: Endpoint, receipt_id: Annotated[str, typer.Option()]
) -> None:
    """Read an existing backup or recovery receipt."""
    _call(endpoint, "GET", f"/api/admin/backups/receipts/{_segment(receipt_id)}")


@service_app.command("templates")
def templates(endpoint: Endpoint, category: str = "") -> None:
    """List visible active templates."""
    _call(endpoint, "GET", "/api/templates?" + urlencode(dict(category=category)))


@service_app.command("template-seed")
def template_seed(endpoint: Endpoint, seed_euid: str = "") -> None:
    """Get the service's template authoring input."""
    _call(
        endpoint, "GET", "/api/templates/seed?" + urlencode(dict(seed_euid=seed_euid))
    )


@service_app.command("creation-template")
def creation_template(endpoint: Endpoint, euid: Key) -> None:
    """Read the chosen instance template and editable properties."""
    _call(endpoint, "GET", f"/api/create/{_segment(exact_euid_key(euid))}")


@service_app.command("instantiate")
def instantiate(
    endpoint: Endpoint, euid: Key, request: Request, apply: Apply = False
) -> None:
    """Create one instance using the owning service's template."""
    _call(
        endpoint,
        "POST",
        f"/api/create/{_segment(exact_euid_key(euid))}",
        request,
        apply=apply,
    )
