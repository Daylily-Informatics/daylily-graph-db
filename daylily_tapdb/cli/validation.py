"""Validation and repair CLI commands."""

from __future__ import annotations

import json
from typing import Optional

import typer
from cli_core_yo import ccyo_out

from daylily_tapdb.cli.db import Environment, _tapdb_connection_for_env
from daylily_tapdb.cli.db_config import get_config_path
from daylily_tapdb.cli.output import dry_run_requested, emit_document
from daylily_tapdb.security_context import invocation_attribution
from daylily_tapdb.validation import (
    assess_object,
    create_repair_record,
    editor_data_for_object,
)
from daylily_tapdb.web.runtime import get_db

validation_app = typer.Typer(help="Ephemeral evidence validation commands")
repair_app = typer.Typer(help="Explicit repair evidence commands")


def _print_payload(payload: dict) -> None:
    emit_document(payload)


def _read_json_object(raw: str, *, label: str) -> dict:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"{label} invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise typer.BadParameter(f"{label} must be a JSON object")
    return payload


@validation_app.command("assess")
def assess(
    euid: str = typer.Argument(..., help="TapDB object EUID to assess"),
    validator_ref: Optional[str] = typer.Option(
        None,
        "--validator-ref",
        help="Override the object's configured validator reference",
    ),
) -> None:
    """Assess one object without persisting an assessment row."""

    config_path = str(get_config_path())
    with get_db(config_path) as conn:
        conn.app_username = "tapdb-cli"
        with conn.session_scope(commit=False) as session:
            try:
                assessment = assess_object(
                    session,
                    euid,
                    validator_ref=validator_ref,
                    context={"surface": "tapdb_cli"},
                )
            except LookupError as exc:
                ccyo_out.error(str(exc))
                raise typer.Exit(1) from exc
    _print_payload(assessment.to_dict())


@validation_app.command("revalidate")
def revalidate(
    euid: str = typer.Argument(..., help="TapDB object EUID to revalidate"),
    validator_ref: Optional[str] = typer.Option(
        None,
        "--validator-ref",
        help="Override the object's configured validator reference",
    ),
) -> None:
    """Re-run validation without persisting an assessment row."""

    config_path = str(get_config_path())
    with get_db(config_path) as conn:
        conn.app_username = "tapdb-cli"
        with conn.session_scope(commit=False) as session:
            try:
                assessment = assess_object(
                    session,
                    euid,
                    validator_ref=validator_ref,
                    context={"surface": "tapdb_cli", "operation": "revalidate"},
                )
            except LookupError as exc:
                ccyo_out.error(str(exc))
                raise typer.Exit(1) from exc
    _print_payload({"revalidated": True, "assessment": assessment.to_dict()})


@validation_app.command("editor-data")
def editor_data(
    euid: str = typer.Argument(..., help="TapDB object EUID to describe"),
    validator_ref: Optional[str] = typer.Option(
        None,
        "--validator-ref",
        help="Override the object's configured validator reference",
    ),
) -> None:
    """Emit editor metadata for raw, structured, and split views."""

    config_path = str(get_config_path())
    with get_db(config_path) as conn:
        conn.app_username = "tapdb-cli"
        with conn.session_scope(commit=False) as session:
            try:
                payload = editor_data_for_object(
                    session,
                    euid,
                    validator_ref=validator_ref,
                    context={"surface": "tapdb_cli"},
                )
            except LookupError as exc:
                ccyo_out.error(str(exc))
                raise typer.Exit(1) from exc
    _print_payload(payload)


@validation_app.command("external-references")
def external_references(
    sample_limit: int = typer.Option(
        25,
        "--sample-limit",
        min=1,
        max=100,
        help="Maximum EUID-only samples per violation category",
    ),
) -> None:
    """Audit canonical XRF state and legacy pseudo-edges without any writes."""

    from daylily_tapdb.external_reference_audit import audit_external_references

    config_path = str(get_config_path())
    with get_db(config_path) as conn:
        conn.app_username = "tapdb-cli"
        with conn.session_scope(commit=False) as session:
            payload = audit_external_references(session, sample_limit=sample_limit)
    _print_payload(payload)
    if not payload["ok"]:
        raise typer.Exit(1)


@repair_app.command("create")
def create(
    euid: str = typer.Argument(..., help="Subject TapDB object EUID"),
    reason: str = typer.Option(..., "--reason", help="Human reason for repair"),
    payload_json: str = typer.Option(
        ...,
        "--payload-json",
        help="Repair payload JSON object; the subject is not mutated",
    ),
    actor: str = typer.Option(
        ...,
        "--actor",
        help="Display actor for the evidence. Root --attribution is required.",
    ),
) -> None:
    """Create an explicit repair evidence object without mutating the subject."""

    if dry_run_requested():
        raise typer.BadParameter("Use objects repair without --apply for a preview")
    if not actor or actor != actor.strip():
        raise typer.BadParameter("--actor must be an explicit, unpadded name")
    repair_payload = _read_json_object(payload_json, label="payload_json")
    attribution = invocation_attribution()
    if attribution is None:
        raise typer.BadParameter("root --attribution is required for writes")
    with _tapdb_connection_for_env(
        Environment.target, app_username=actor, attribution=attribution
    ) as conn:
        with conn.session_scope(commit=True) as session:
            try:
                result = create_repair_record(
                    session,
                    domain_code=conn.domain_code,
                    subject_euid=euid,
                    actor=actor,
                    reason=reason,
                    repair_payload=repair_payload,
                    governance_context={"surface": "tapdb_cli"},
                )
            except (LookupError, PermissionError, ValueError) as exc:
                ccyo_out.error(str(exc))
                raise typer.Exit(1) from exc
    _print_payload(result)
