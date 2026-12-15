"""Governed TapDB object operator CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

import typer

from daylily_tapdb.cli.db import Environment, _tapdb_connection_for_env
from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.cli.output import dry_run_requested as _dry_run_requested
from daylily_tapdb.cli.output import preview_or_emit as _emit
from daylily_tapdb.security_context import Attribution, invocation_attribution
from daylily_tapdb.services.object_operations import (
    ObjectSelector,
    get_object,
    repair_object,
    soft_delete_object,
    update_object,
)
from daylily_tapdb.services.object_search import search_objects
from daylily_tapdb.timing import cli_timing

objects_app = typer.Typer(help="Exact-selector object reads and governed mutations")
scope_app = typer.Typer(help="Exact reviewed native operator scope correction")
objects_app.add_typer(scope_app, name="scope-correct")


def _actor(value: str) -> str:
    if not value or value != value.strip():
        raise typer.BadParameter("--actor must be an explicit, unpadded name")
    return value


def _selector(
    *, euid: str, machine_uuid: str, uid: int | None, record_type: str
) -> ObjectSelector:
    return ObjectSelector(
        euid=euid or None,
        machine_uuid=machine_uuid.strip() or None,
        uid=uid,
        record_type=record_type.strip() or None,
    ).validated()


def _changes(values: list[str]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for item in values:
        if "=" not in item:
            raise typer.BadParameter("--set requires FIELD=JSON_VALUE")
        field, raw = item.split("=", 1)
        field = field.strip()
        if not field:
            raise typer.BadParameter("--set field may not be blank")
        if field in result:
            raise typer.BadParameter(f"--set repeats {field}")
        try:
            result[field] = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise typer.BadParameter(f"--set {field} requires valid JSON") from exc
    return result


def _connection(actor: str):
    return _tapdb_connection_for_env(Environment.target, app_username=actor)


@objects_app.command("search")
def objects_search(
    q: str = typer.Option("", "--query", "-q"),
    text_strategy: str = typer.Option("candidate", "--text-strategy"),
    name_like: str = typer.Option("", "--name-like"),
    euid_like: str = typer.Option("", "--euid-like"),
    euid: str = typer.Option("", "--euid"),
    record_type: str = typer.Option("all", "--record-type"),
    category: str = typer.Option("", "--category"),
    type_name: str = typer.Option("", "--type"),
    subtype: str = typer.Option("", "--subtype"),
    tenant_id: str = typer.Option("", "--tenant-id"),
    relationship_type: str = typer.Option("", "--relationship-type"),
    limit: int = typer.Option(25, "--limit", min=1, max=100),
    cursor: str = typer.Option("", "--cursor"),
    actor: str = typer.Option(..., "--actor"),
    debug_timing: Annotated[
        bool,
        typer.Option("--debug-timing", help="Write value-free timing events to stderr"),
    ] = False,
) -> None:
    cfg = get_db_config()
    effective_actor = _actor(actor)
    with cli_timing(debug_timing), _connection(effective_actor) as conn:
        with conn.session_scope(commit=False) as session:
            payload = search_objects(
                session,
                service_name=cfg["client_id"],
                q=q,
                text_strategy=text_strategy,
                name_like=name_like,
                euid_like=euid_like,
                euid=euid,
                record_type=record_type,
                category=category,
                type_name=type_name,
                subtype=subtype,
                tenant_id=tenant_id,
                relationship_type=relationship_type,
                limit=limit,
                cursor=cursor,
            )
    _emit(payload)


@objects_app.command("link")
def objects_link(
    actor: str = typer.Option(..., "--actor"),
    euid: str = typer.Option(..., "--euid"),
    related_euid: str = typer.Option(..., "--related-euid"),
    expected_revision: int = typer.Option(..., min=1),
    related_expected_revision: int = typer.Option(..., min=1),
    direction: str = typer.Option(..., "--direction"),
    relationship_type: str = typer.Option(..., "--relationship-type"),
    v0_edge: Path | None = typer.Option(None, "--v0-edge", exists=True, dir_okay=False),
    apply: bool = typer.Option(False, "--apply"),
) -> None:
    """Link two local instances. Both displayed revisions are required."""
    from daylily_tapdb.services.gui_lineage import add_object_lineage

    if not apply or _dry_run_requested():
        raise typer.BadParameter(
            "objects link requires --apply and cannot run in dry-run mode"
        )
    ctx = invocation_attribution()
    if ctx is None:
        raise typer.BadParameter("root --attribution is required for writes")
    with (
        _tapdb_connection_for_env(
            Environment.target,
            app_username=_actor(actor),
            attribution=ctx,
        ) as conn,
        conn.session_scope(commit=True) as session,
    ):
        receipt = add_object_lineage(
            session,
            euid=euid,
            related_euid=related_euid,
            expected_revision=expected_revision,
            related_expected_revision=related_expected_revision,
            direction=direction,
            relationship_type=relationship_type,
            v0_edge=json.loads(v0_edge.read_text()) if v0_edge else None,
        )
    _emit(receipt)


@objects_app.command("graph")
def objects_graph(
    actor: str = typer.Option(..., "--actor"),
    start_euid: str = typer.Option("", "--start-euid"),
    depth: int = typer.Option(2, min=0, max=10),
    max_nodes: int = typer.Option(200, min=1, max=1000),
    max_edges: int = typer.Option(500, min=1, max=5000),
) -> None:
    """Read the live management graph, including truncation and boundary flags."""
    from daylily_tapdb.security_context import configured_graph_tenant_scope
    from daylily_tapdb.services.gui_graph import read_graph

    cfg = get_db_config()
    with (
        _connection(_actor(actor)) as conn,
        conn.session_scope(read_snapshot=True) as session,
    ):
        result = read_graph(
            session,
            service_id=cfg["client_id"],
            start_euid=start_euid,
            depth=depth,
            max_nodes=max_nodes,
            max_edges=max_edges,
            tenant_scope=configured_graph_tenant_scope(cfg),
        )
    _emit(result)


@objects_app.command("federated-search")
def federated_search(
    request: Path = typer.Option(..., "--request", exists=True, dir_okay=False),
    fleet: Path = typer.Option(..., "--fleet", exists=True, dir_okay=False),
    service_id: str = typer.Option(..., "--service-id"),
    partial: bool = typer.Option(False, "--partial"),
) -> None:
    """Search explicitly admitted services, following only typed references."""
    import asyncio

    from pydantic import TypeAdapter

    from daylily_tapdb.cli.remote import ServiceEndpoint, federated_pages
    from daylily_tapdb.services.combined_search import CombinedSearchRequest

    query = CombinedSearchRequest.model_validate_json(request.read_bytes())
    endpoints = TypeAdapter(list[ServiceEndpoint]).validate_json(fleet.read_bytes())
    _emit(asyncio.run(federated_pages(endpoints, service_id, query, partial=partial)))


@objects_app.command("combined-search")
def combined_search(
    request: Path = typer.Option(..., "--request", exists=True, dir_okay=False),
    actor: str = typer.Option(..., "--actor"),
) -> None:
    """Find matching instances reachable via bounded, active local lineage."""
    from daylily_tapdb.security_context import configured_graph_tenant_scope
    from daylily_tapdb.services.combined_search import (
        CombinedSearchRequest,
        search_combined,
    )

    query = CombinedSearchRequest.model_validate_json(request.read_bytes())
    cfg = get_db_config()
    with (
        _connection(_actor(actor)) as conn,
        conn.session_scope(read_snapshot=True) as session,
    ):
        result = search_combined(
            session,
            request=query,
            service_name=cfg["client_id"],
            tenant_scope=configured_graph_tenant_scope(cfg),
        )
    _emit(result)


def _selector_options(
    euid: str,
    machine_uuid: str,
    uid: int | None,
    record_type: str,
) -> ObjectSelector:
    return _selector(
        euid=euid, machine_uuid=machine_uuid, uid=uid, record_type=record_type
    )


@objects_app.command("get")
def objects_get(
    euid: str = typer.Option("", "--euid"),
    machine_uuid: str = typer.Option("", "--machine-uuid"),
    uid: int | None = typer.Option(None, "--uid", min=1),
    record_type: str = typer.Option("", "--record-type"),
    include_deleted: bool = typer.Option(False, "--include-deleted"),
    actor: str = typer.Option(..., "--actor"),
    debug_timing: Annotated[
        bool,
        typer.Option("--debug-timing", help="Write value-free timing events to stderr"),
    ] = False,
) -> None:
    selector = _selector_options(euid, machine_uuid, uid, record_type)
    effective_actor = _actor(actor)
    with cli_timing(debug_timing), _connection(effective_actor) as conn:
        with conn.session_scope(commit=False) as session:
            payload = get_object(session, selector, include_deleted=include_deleted)
    _emit(payload)


@objects_app.command("update")
def objects_update(
    set_values: list[str] = typer.Option(..., "--set", help="FIELD=JSON_VALUE"),
    euid: str = typer.Option("", "--euid"),
    machine_uuid: str = typer.Option("", "--machine-uuid"),
    uid: int | None = typer.Option(None, "--uid", min=1),
    record_type: str = typer.Option("", "--record-type"),
    expected_revision: int | None = typer.Option(None, "--expected-revision", min=0),
    attribution: Path | None = typer.Option(
        None, "--attribution", exists=True, dir_okay=False
    ),
    apply: bool = typer.Option(False, "--apply"),
    actor: str = typer.Option(..., "--actor"),
) -> dict[str, Any] | None:
    effective_apply = apply and not _dry_run_requested()
    selector = _selector_options(euid, machine_uuid, uid, record_type)
    effective_actor = _actor(actor)
    ctx = (
        Attribution(**json.loads(attribution.read_text()))
        if attribution
        else invocation_attribution()
    )
    if effective_apply and ctx is None:
        raise typer.BadParameter("--attribution is required for writes")
    with _tapdb_connection_for_env(
        Environment.target, app_username=effective_actor, attribution=ctx
    ) as conn:
        with conn.session_scope(commit=effective_apply) as session:
            payload = update_object(
                session,
                selector,
                _changes(set_values),
                actor=effective_actor,
                dry_run=not effective_apply,
                expected_revision=expected_revision,
            )
    return _emit(payload)


@objects_app.command("repair")
def objects_repair(
    reason: str = typer.Option(..., "--reason"),
    repair_json: str = typer.Option(..., "--repair-json"),
    euid: str = typer.Option("", "--euid"),
    machine_uuid: str = typer.Option("", "--machine-uuid"),
    uid: int | None = typer.Option(None, "--uid", min=1),
    record_type: str = typer.Option("", "--record-type"),
    apply: bool = typer.Option(False, "--apply"),
    actor: str = typer.Option(..., "--actor"),
) -> dict[str, Any] | None:
    effective_apply = apply and not _dry_run_requested()
    selector = _selector_options(euid, machine_uuid, uid, record_type)
    try:
        repair_payload = json.loads(repair_json)
    except json.JSONDecodeError as exc:
        raise typer.BadParameter("--repair-json must be valid JSON") from exc
    if not isinstance(repair_payload, dict):
        raise typer.BadParameter("--repair-json must contain a JSON object")
    cfg = get_db_config()
    effective_actor = _actor(actor)
    if effective_apply and invocation_attribution() is None:
        raise typer.BadParameter("root --attribution is required for writes")
    with _connection(effective_actor) as conn:
        with conn.session_scope(commit=effective_apply) as session:
            payload = repair_object(
                session,
                selector,
                domain_code=cfg["domain_code"],
                actor=effective_actor,
                reason=reason,
                repair_payload=repair_payload,
                dry_run=not effective_apply,
            )
    return _emit(payload)


@objects_app.command("delete")
def objects_delete(
    euid: str = typer.Option("", "--euid"),
    machine_uuid: str = typer.Option("", "--machine-uuid"),
    uid: int | None = typer.Option(None, "--uid", min=1),
    record_type: str = typer.Option("", "--record-type"),
    expected_revision: int | None = typer.Option(None, "--expected-revision", min=0),
    attribution: Path | None = typer.Option(
        None, "--attribution", exists=True, dir_okay=False
    ),
    apply: bool = typer.Option(False, "--apply"),
    actor: str = typer.Option(..., "--actor"),
) -> dict[str, Any] | None:
    effective_apply = apply and not _dry_run_requested()
    selector = _selector_options(euid, machine_uuid, uid, record_type)
    effective_actor = _actor(actor)
    ctx = (
        Attribution(**json.loads(attribution.read_text()))
        if attribution
        else invocation_attribution()
    )
    if effective_apply and ctx is None:
        raise typer.BadParameter("--attribution is required for writes")
    with _tapdb_connection_for_env(
        Environment.target, app_username=effective_actor, attribution=ctx
    ) as conn:
        with conn.session_scope(commit=effective_apply) as session:
            payload = soft_delete_object(
                session,
                selector,
                actor=effective_actor,
                dry_run=not effective_apply,
                expected_revision=expected_revision,
            )
    return _emit(payload)


__all__ = ["objects_app"]


@scope_app.command("preview")
def scope_preview(
    request: str = typer.Option(..., "--request"),
    receipt: str = typer.Option(..., "--receipt"),
) -> None:
    from daylily_tapdb.services.scope_corrections import (
        load_scope_document,
        preview_scope_correction,
        validate_request,
        write_scope_document,
    )

    inputs = validate_request(load_scope_document(request))
    with _tapdb_connection_for_env(
        Environment.target, app_username=inputs["actor"], connection_role="operator"
    ) as conn:
        with conn.session_scope(commit=False) as session:
            payload = preview_scope_correction(session, inputs)
    write_scope_document(receipt, payload)
    _emit({"status": "preview", "sha256": payload["sha256"], "receipt": receipt})


@scope_app.command("apply")
def scope_apply(
    plan: str = typer.Option(..., "--plan"),
    expected_plan_sha256: str = typer.Option(..., "--expected-plan-sha256"),
    receipt: str = typer.Option(..., "--receipt"),
) -> None:
    from daylily_tapdb.services.scope_corrections import (
        apply_scope_correction,
        load_scope_document,
        validate_request,
        write_scope_document,
    )

    if _dry_run_requested():
        raise typer.BadParameter(
            "scope-correct apply cannot run with global dry-run; use preview"
        )
    if invocation_attribution() is None:
        raise typer.BadParameter("root --attribution is required for writes")
    document = load_scope_document(plan)
    inputs = validate_request(document["request"])
    with _tapdb_connection_for_env(
        Environment.target, app_username=inputs["actor"], connection_role="operator"
    ) as conn:
        with conn.session_scope(commit=True) as session:
            payload = apply_scope_correction(session, document, expected_plan_sha256)
    payload["status"] = "committed"
    write_scope_document(receipt, payload)
    _emit(payload)


@scope_app.command("status")
def scope_status(
    plan: str = typer.Option(..., "--plan"),
    expected_plan_sha256: str = typer.Option(..., "--expected-plan-sha256"),
    receipt: str = typer.Option(..., "--receipt"),
) -> None:
    from daylily_tapdb.services.scope_corrections import (
        get_scope_correction_status,
        load_scope_document,
        validate_request,
        write_scope_document,
    )

    document = load_scope_document(plan)
    inputs = validate_request(document["request"])
    with _tapdb_connection_for_env(
        Environment.target, app_username=inputs["actor"], connection_role="operator"
    ) as conn:
        with conn.session_scope(commit=False) as session:
            payload = get_scope_correction_status(
                session, document, expected_plan_sha256
            )
    write_scope_document(receipt, payload)
    _emit(payload)
