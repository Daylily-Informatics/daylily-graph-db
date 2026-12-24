"""Explicit operator adapter for the TapDB 19 migration service."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

import typer
from cli_core_yo import ccyo_out
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    ValidationError,
    field_validator,
)

from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.cli.identity import _read
from daylily_tapdb.cli.output import dry_run_requested, emit_document, preview_or_emit
from daylily_tapdb.migration19 import (
    AppliedIssuerTransition,
    BoundMember,
    Endpoint,
    Migration,
    RecoveryError,
    RenamedMember,
    adopt,
    adopt_bound_member,
    adopt_renamed_member,
    initialize_origin,
    journal,
    scope,
)
from daylily_tapdb.migration19.binding_recovery import BindingSuccessor
from daylily_tapdb.migration19.cutoff import CutoffRequest, reviewed_request
from daylily_tapdb.migration19.renamed import BOUND_HISTORY, HISTORY
from daylily_tapdb.migration19.reservations import BackupRecovery
from daylily_tapdb.migration19.state import runtime_member
from daylily_tapdb.migration_identity import write_json_receipt
from daylily_tapdb.runtime_principal import RuntimePrincipalError
from daylily_tapdb.security_context import invocation_attribution

state_app = typer.Typer(help="Manage a migration family's external recovery authority")


class Controls(BaseModel):
    model_config = ConfigDict(extra="forbid")
    control_config: Path
    provider_contract: Path | None
    observer_config: Path | None


class Source(Controls):
    config: Path


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")
    family: str
    work: Path
    target: Controls
    source: Source | None
    sequence_mappings: dict[str, Any]
    euid_cutoff: Annotated[CutoffRequest | None, BeforeValidator(reviewed_request)] = (
        None
    )
    applied_issuer_transition: AppliedIssuerTransition | None = None

    @field_validator("applied_issuer_transition", mode="before")
    @classmethod
    def _explicit_transition(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("Omit applied_issuer_transition unless selecting receipts")
        return value


def _actor():
    actor = invocation_attribution()
    if actor is None:
        raise RecoveryError("Explicit root --attribution is required")
    return actor


def _fail(exc: Exception) -> None:
    if isinstance(exc, ValidationError):
        message = str(
            exc.errors(include_input=False, include_url=False, include_context=False)
        )
    elif isinstance(exc, (ValueError, OSError, RuntimePrincipalError)):
        message = str(exc)
    else:
        message = type(exc).__name__
    ccyo_out.emit_error_json("migration_error", message)
    raise SystemExit(2)


def _config(path: Path) -> dict:
    if not path.is_absolute() or not path.is_file():
        raise RecoveryError("Use an existing absolute operator configuration")
    return get_db_config(config_path=path)


def _endpoint(cfg: dict, controls: Controls, mappings: dict) -> Endpoint:
    control = _config(controls.control_config)
    if controls.observer_config and not controls.observer_config.is_absolute():
        raise RecoveryError("Select an absolute observer configuration")
    return Endpoint(
        cfg,
        control,
        _read(controls.provider_contract) if controls.provider_contract else None,
        controls.observer_config,
        mappings,
    )


def migrate(
    request: Annotated[Path, typer.Option("--request")],
    state: Annotated[Path, typer.Option("--state")],
    plan: Annotated[Path, typer.Option("--plan")],
    skip_internal_update: Annotated[
        bool, typer.Option("--skip-internal-update")
    ] = False,
    internal_update_only: Annotated[
        bool, typer.Option("--internal-update-only")
    ] = False,
    apply: Annotated[bool, typer.Option("--apply")] = False,
    resume: Annotated[bool, typer.Option("--resume")] = False,
    accept_euid_format_change: Annotated[
        str | None, typer.Option("--accept-euid-format-change")
    ] = None,
    reconcile_stage: Annotated[str | None, typer.Option("--reconcile-stage")] = None,
    attempt: Annotated[int | None, typer.Option("--attempt")] = None,
    no_commit: Annotated[Path | None, typer.Option("--no-commit")] = None,
    preserved_backup: Annotated[Path | None, typer.Option("--preserved-backup")] = None,
    replan_sql: Annotated[Path | None, typer.Option("--replan-sql")] = None,
    approved_sql: Annotated[Path | None, typer.Option("--approved-sql")] = None,
    binding_successor: Annotated[
        Path | None, typer.Option("--binding-successor")
    ] = None,
) -> dict[str, Any] | None:
    """Plan or apply transfer and release updates. Resume with the same plan and selection."""
    try:
        mode = scope(
            skip_internal_update=skip_internal_update,
            internal_update_only=internal_update_only,
        )
        if not plan.is_absolute():
            raise RecoveryError("Select an absolute plan path")
        if preserved_backup is not None and (
            reconcile_stage != "backup" or no_commit is None or not internal_update_only
        ):
            raise RecoveryError(
                "Preserved backup requires in-place no-commit reconciliation"
            )
        if binding_successor is not None and (
            reconcile_stage != "binding"
            or no_commit is None
            or not internal_update_only
            or preserved_backup is not None
            or approved_sql is not None
            or replan_sql is not None
        ):
            raise RecoveryError(
                "Binding recovery requires a separate no-start decision"
            )
        if replan_sql is not None or approved_sql is not None:
            if (
                reconcile_stage != "sql"
                or attempt is None
                or not internal_update_only
                or resume
                or accept_euid_format_change is not None
                or preserved_backup is not None
                or (
                    replan_sql is not None
                    and (
                        apply
                        or approved_sql is not None
                        or no_commit is not None
                        or not replan_sql.is_absolute()
                        or replan_sql == plan
                    )
                )
                or (approved_sql is not None and (not apply or no_commit is None))
            ):
                raise RecoveryError(
                    "Plan and approve SQL separately for the pending in-place attempt"
                )
        elif reconcile_stage is not None:
            if (
                not apply
                or resume
                or attempt is None
                or accept_euid_format_change is not None
            ):
                raise RecoveryError(
                    "Reconcile separately with --apply and the pending --attempt"
                )
        elif attempt is not None or no_commit is not None:
            raise RecoveryError(
                "An attempt or no-commit decision requires --reconcile-stage"
            )
        if (resume or accept_euid_format_change is not None) and not apply:
            raise RecoveryError("Resume and format acceptance require --apply")
        actor = _actor()
        spec = Request.model_validate(_read(request))
        if (spec.source is None) != internal_update_only:
            raise RecoveryError(
                "Use source=null for an internal update, an explicit source for transfer"
            )
        target = _endpoint(get_db_config(), spec.target, spec.sequence_mappings)
        source = (
            _endpoint(_config(spec.source.config), spec.source, spec.sequence_mappings)
            if spec.source
            else None
        )
        dry = dry_run_requested()
        with journal(
            state, spec.family, actor.actor_subject, write=apply and not dry
        ) as log:
            runner = Migration(
                log=log,
                target=target,
                source=source,
                attribution=actor,
                work=spec.work,
                mode=mode,
                euid_cutoff=spec.euid_cutoff,
                applied_issuer_transition=spec.applied_issuer_transition,
            )
            if binding_successor is not None:
                selection = BindingSuccessor.model_validate(_read(binding_successor))
                runner.reconcile(
                    _read(plan),
                    attempt=attempt,
                    stage="binding",
                    rollback=no_commit,
                    binding_successor=selection,
                    dry_run=dry,
                )
                return preview_or_emit(
                    {
                        "status": "planned" if dry else "reconciled",
                        "stage": "binding",
                        "operation": runner.op,
                        "attempt": attempt,
                        "successor_release": selection.successor_release,
                    }
                )
            if replan_sql is not None:
                proposal = runner.replan_sql(_read(plan), attempt=attempt)
                if not dry:
                    write_json_receipt(replan_sql, proposal)
                return preview_or_emit(proposal)
            if approved_sql is not None:
                runner.reconcile(
                    _read(plan),
                    attempt=attempt,
                    stage="sql",
                    rollback=no_commit,
                    approved_sql=approved_sql,
                    dry_run=dry,
                )
                return preview_or_emit(
                    {
                        "status": "planned" if dry else "reconciled",
                        "stage": "sql",
                        "operation": runner.op,
                        "attempt": attempt,
                    }
                )
            if not apply:
                outcome = runner.prepare()
                if not dry:
                    write_json_receipt(plan, outcome)
                return preview_or_emit(outcome)
            prepared = _read(plan)
            if preserved_backup is not None:
                selection = BackupRecovery.model_validate(_read(preserved_backup))
                runner.reconcile(
                    prepared,
                    attempt=attempt,
                    stage="backup",
                    rollback=no_commit,
                    preserved_backup=selection,
                    dry_run=dry,
                )
                return preview_or_emit(
                    {
                        "status": "planned" if dry else "reconciled",
                        "stage": "backup",
                        "operation": runner.op,
                        "attempt": attempt,
                        "successor_release": selection.successor_release,
                        "preserved_count": len(selection.reservations),
                    }
                )
            if dry:
                return {
                    "dry_run": True,
                    "plan": prepared,
                    "reconcile_stage": reconcile_stage,
                }
            if reconcile_stage is not None:
                runner.reconcile(
                    prepared, attempt=attempt, stage=reconcile_stage, rollback=no_commit
                )
                outcome = {
                    "status": "reconciled",
                    "stage": reconcile_stage,
                    "operation": runner.op,
                    "attempt": attempt,
                }
            else:
                outcome = runner.run(
                    prepared,
                    resume=resume,
                    acceptance=accept_euid_format_change,
                    progress=lambda event: typer.echo(
                        json.dumps(event, sort_keys=True), err=True
                    ),
                )
    except Exception as exc:
        _fail(exc)
        return None
    emit_document(outcome)
    if outcome["status"] == "awaiting_approval":
        raise SystemExit(3)
    return None


@state_app.command("init")
def init_state(
    state: Annotated[Path, typer.Option("--state")],
    family: Annotated[str, typer.Option("--family")],
    mappings: Annotated[Path, typer.Option("--sequence-mappings")],
    authorization: Annotated[str, typer.Option("--first-writer-authorization")],
    apply: Annotated[bool, typer.Option("--apply")] = False,
) -> dict[str, Any] | None:
    """Enroll a fresh installation before its first service launch."""
    try:
        actor = _actor()
        result = {"state": str(state), "family": family}
        if not apply or dry_run_requested():
            return preview_or_emit({**result, "status": "planned"})
        initialize_origin(
            state,
            family=family,
            cfg=get_db_config(),
            mappings=_read(mappings),
            actor=actor.actor_subject,
            authorization=authorization,
        )
        emit_document({**result, "status": "initialized"})
    except Exception as exc:
        _fail(exc)
    return None


@state_app.command("adopt")
def adopt_state(
    state: Annotated[Path, typer.Option("--state")],
    handoff: Annotated[Path, typer.Option("--handoff")],
    runtime_binding: Annotated[Path | None, typer.Option("--runtime-binding")] = None,
    apply: Annotated[bool, typer.Option("--apply")] = False,
    renamed_member: Annotated[Path | None, typer.Option("--renamed-member")] = None,
    rename_plan: Annotated[Path | None, typer.Option("--rename-plan")] = None,
    bound_member: Annotated[Path | None, typer.Option("--bound-member")] = None,
    binding_plan: Annotated[Path | None, typer.Option("--binding-plan")] = None,
) -> dict[str, Any] | None:
    """Initialize a new authority once from an outgoing operator's handoff."""
    try:
        actor = _actor()
        payload = _read(handoff)
        if bound_member is not None or binding_plan is not None:
            if (
                bound_member is None
                or binding_plan is None
                or runtime_binding is not None
                or renamed_member is not None
                or rename_plan is not None
            ):
                raise RecoveryError("Select only --bound-member with --binding-plan")
            dry = dry_run_requested()
            return preview_or_emit(
                adopt_bound_member(
                    state,
                    payload,
                    BoundMember.model_validate(_read(bound_member)),
                    get_db_config(),
                    actor=actor.actor_subject,
                    plan=binding_plan,
                    apply=apply and not dry,
                    dry_run=dry,
                )
            )
        if renamed_member is not None or rename_plan is not None:
            if (
                runtime_binding is not None
                or renamed_member is None
                or rename_plan is None
            ):
                raise RecoveryError(
                    "Use --renamed-member and --rename-plan together without --runtime-binding"
                )
            dry = dry_run_requested()
            return preview_or_emit(
                adopt_renamed_member(
                    state,
                    payload,
                    RenamedMember.model_validate(_read(renamed_member)),
                    get_db_config(),
                    actor=actor.actor_subject,
                    plan=rename_plan,
                    apply=apply and not dry,
                    dry_run=dry,
                )
            )
        if payload.get("format") == BOUND_HISTORY:
            raise RecoveryError("Bound history requires explicit bound-member adoption")
        if payload.get("format") == HISTORY or "archived_member" in payload.get(
            "positions", {}
        ):
            raise RecoveryError(
                "Rename history requires explicit renamed-member adoption"
            )
        binding = _read(runtime_binding) if runtime_binding is not None else None
        cfg = get_db_config() if binding is not None else None
        result = {"family": payload["family_id"], "state": str(state)}
        if not apply or dry_run_requested():
            member = (
                runtime_member(payload, binding, cfg)
                if binding is not None
                else payload["member"]
            )
            return preview_or_emit({**result, "member": member, "status": "planned"})
        member = adopt(
            state, payload, actor=actor.actor_subject, binding=binding, cfg=cfg
        )
        emit_document({**result, "member": member, "status": "adopted"})
    except Exception as exc:
        _fail(exc)
    return None


@state_app.command("status")
def status(
    state: Annotated[Path, typer.Option("--state")],
    family: Annotated[str, typer.Option("--family")],
    operation: Annotated[str | None, typer.Option("--operation")] = None,
) -> None:
    """Read the current checkpoint or one named operation without connecting to PostgreSQL."""
    try:
        with journal(state, family, _actor().actor_subject, write=False) as log:
            current = log.current()
            result = {
                "family": family,
                "generation": current.generation,
                "active": current.active,
                "member": current.member,
                "issuer": current.issuer,
            }
            if operation is not None:
                result.update(
                    operation=log.operation(operation), events=log.events(operation)
                )
            emit_document(result)
    except Exception as exc:
        _fail(exc)
