"""Explicit native operator plan/apply for prospective issuance changes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer
from cli_core_yo import ccyo_out

from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.cli.identity import _read
from daylily_tapdb.cli.output import dry_run_requested, emit_document, preview_or_emit
from daylily_tapdb.grants import (
    GrantDecision,
    bind_successor,
    grant_status,
    writer_grant_receipt,
)
from daylily_tapdb.issuance_lifecycle import transition_issuance_profile
from daylily_tapdb.runtime_principal import RuntimePrincipalError, _write_receipt
from daylily_tapdb.security_context import invocation_attribution

issuance_app = typer.Typer(
    help="Receipt-bound prospective native issuance profile transitions"
)


def _grant_error(exc: Exception) -> NoReturn:
    message = (
        str(exc)
        if isinstance(exc, (ValueError, RuntimePrincipalError))
        else f"Invalid grant evidence or input ({type(exc).__name__})"
    )
    ccyo_out.emit_error_json("issuance_grant_error", message)
    raise SystemExit(2) from None


@issuance_app.command("bind-successor")
def bind_replacement(
    decisions: list[Path] = typer.Option(
        ...,
        "--decision",
        help="Repeat once per writable APP with an absolute transfer file",
    ),
    restore_result: Path = typer.Option(
        ..., "--restore-result", help="Completed fenced relocation result"
    ),
    receipt: Path = typer.Option(
        ..., "--receipt", help="Absolute native runtime bind plan to create or consume"
    ),
    apply: bool = typer.Option(
        False, "--apply", help="Apply the reviewed native writer binding"
    ),
) -> dict[str, Any] | None:
    """Plan or apply runtime binding for a holder-approved replacement writer."""
    try:
        preview = dry_run_requested()
        result = bind_successor(
            get_db_config(),
            decisions=[GrantDecision.model_validate(_read(path)) for path in decisions],
            restore_result=_read(restore_result),
            receipt_path=receipt,
            apply=apply and not preview,
            preview_only=preview,
        )
    except Exception as exc:
        _grant_error(exc)
    return preview_or_emit(result)


@issuance_app.command("grant-record")
def record_grant(
    decision: Path = typer.Option(
        ..., "--decision", help="Absolute holder decision JSON"
    ),
    stage: str = typer.Option(..., "--stage", help="acknowledged or applied"),
    receipt: Path = typer.Option(..., "--receipt", help="New absolute writer receipt"),
    native_result: Path | None = typer.Option(
        None, "--native-result", help="Applied operator result for this writer"
    ),
    restore_result: Path | None = typer.Option(
        None, "--restore-result", help="Completed fenced recovery result for transfer"
    ),
) -> dict[str, Any] | None:
    """Record existing operator evidence locally. Never change authority or contact a writer."""
    try:
        requested = GrantDecision.model_validate(_read(decision))
        applying_grant = stage == "applied" and requested.requests_issuance
        payload = writer_grant_receipt(
            get_db_config() if applying_grant else None,
            decision=requested,
            attribution=invocation_attribution(),
            stage=stage,
            native_result=_read(native_result) if native_result else None,
            restore_result=_read(restore_result) if restore_result else None,
        )
        if dry_run_requested():
            return {"status": "planned", "stage": stage, "receipt": str(receipt)}
        _write_receipt(receipt, payload)
    except Exception as exc:
        _grant_error(exc)
    emit_document({"stage": stage, "receipt": str(receipt)})
    return None


@issuance_app.command("grant-status")
def describe_grant(
    decision: Path = typer.Option(
        ..., "--decision", help="Absolute holder decision JSON"
    ),
    reachability: str = typer.Option(
        ..., "--reachability", help="reachable or unreachable"
    ),
    acknowledgement: Path | None = typer.Option(None, "--acknowledgement"),
    last_applied: Path | None = typer.Option(None, "--last-applied"),
    restore_result: Path | None = typer.Option(None, "--restore-result"),
) -> None:
    """Compare one holder decision and the latest local receipts without connecting."""
    try:
        status = grant_status(
            GrantDecision.model_validate(_read(decision)),
            reachability=reachability,
            acknowledgement=_read(acknowledgement) if acknowledgement else None,
            last_applied=_read(last_applied) if last_applied else None,
            restore_result=_read(restore_result) if restore_result else None,
        )
    except Exception as exc:
        _grant_error(exc)
    emit_document(status)


@issuance_app.command("claim-external-reference-prefix")
def claim_external_reference_prefix(
    prefix: str = typer.Option(
        ..., "--prefix", help="Exact prefix granted by this domain holder"
    ),
) -> None:
    """Register the exact issuer in the configured writable Meridian holder registry."""
    from daylily_tapdb.issuance import (
        IssuanceProfile,
        claim_issuer_prefix,
        profile_from_config,
    )

    try:
        actor = invocation_attribution()
        if actor is None:
            raise ValueError(
                "Explicit root --attribution is required for this issuer claim"
            )
        cfg = get_db_config()
        current = profile_from_config(cfg).to_dict()
        IssuanceProfile.from_mapping({**current, "external_reference_prefix": prefix})
        claim_issuer_prefix(cfg, prefix)
        emit_document(
            {
                "status": "assigned",
                "domain": cfg["domain_code"],
                "prefix": prefix,
                "issuer_app_code": cfg["owner_repo_name"],
                "registry": cfg["prefix_ownership_registry_path"],
                "actor": actor.actor_subject,
            }
        )
    except (ValueError, OSError) as exc:
        ccyo_out.emit_error_json("issuance_claim_error", str(exc))
        raise SystemExit(2) from None


def announce_issuance(cfg: dict[str, Any]) -> None:
    """Keep diagnostics separate from the machine-readable result on stdout."""
    from daylily_tapdb.issuance import profile_from_config

    fmt = profile_from_config(cfg).euid_format()
    message = (
        f"Configured EUID issuance: profile {fmt['profile_version']}, "
        f"spec {fmt['spec_version']}, {fmt['hyphens']} hyphens. "
        "This operation preserves the issuance format."
    )
    if fmt["warning"]:
        message += " Warning: " + fmt["warning"]
    typer.echo(message, err=True)


@issuance_app.command("transition")
def transition(
    expected_profile_json: str = typer.Option(
        ...,
        "--expected-profile-json",
        help="Exact existing native issuance profile JSON",
    ),
    new_profile_json: str = typer.Option(
        ..., "--new-profile-json", help="Exact requested prospective allocation profile"
    ),
    receipt: Path = typer.Option(
        ...,
        "--receipt",
        help="Absolute plan receipt: create first, consume unchanged with --apply",
    ),
    apply: bool = typer.Option(
        False, "--apply", help="Apply the reviewed prospective allocator transition"
    ),
    accept_euid_format_change: Annotated[
        str | None,
        typer.Option(
            "--accept-euid-format-change",
            help="On format-changing apply only, supply the exact reviewed target specification.",
        ),
    ] = None,
) -> dict[str, Any] | None:
    """Change future role, template or external-reference allocation while retaining persisted identities.

    Requires an explicit root --attribution envelope and configured native
    operator. The config retains the expected old profile until apply succeeds.
    """
    try:
        attribution = invocation_attribution()
        if attribution is None:
            raise ValueError(
                "Explicit root --attribution is required for this operator plan/apply"
            )
        result = transition_issuance_profile(
            get_db_config(),
            expected_profile=json.loads(expected_profile_json),
            new_profile=json.loads(new_profile_json),
            attribution=attribution,
            receipt_path=receipt,
            apply=apply and not dry_run_requested(),
            preview_only=dry_run_requested(),
            accept_euid_format_change=accept_euid_format_change,
        )
    except Exception as exc:
        message = (
            str(exc)
            if isinstance(exc, (ValueError, RuntimePrincipalError))
            else type(exc).__name__
        )
        ccyo_out.emit_error_json("issuance_transition_error", message)
        raise SystemExit(2) from None
    return preview_or_emit(result)
