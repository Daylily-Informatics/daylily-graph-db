"""Explicit native operator plan/apply for prospective issuance changes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

import typer
from cli_core_yo import ccyo_out

from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.cli.output import dry_run_requested, emit_document, preview_or_emit
from daylily_tapdb.issuance_lifecycle import transition_issuance_profile
from daylily_tapdb.runtime_principal import RuntimePrincipalError
from daylily_tapdb.security_context import invocation_attribution

issuance_app = typer.Typer(
    help="Receipt-bound prospective native issuance profile transitions"
)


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
