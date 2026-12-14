"""Thin CLI for the shared native integrity operations."""

from __future__ import annotations

import json
from pathlib import Path

import typer

from daylily_tapdb.cli.db import Environment, _tapdb_connection_for_env
from daylily_tapdb.cli.output import dry_run_requested, emit_document
from daylily_tapdb.security_context import Attribution, invocation_attribution
from daylily_tapdb.services.integrity_operations import (
    WRITE_OPERATIONS,
    execute_integrity_operation,
)

history_app = typer.Typer(
    help="Read-only historical boundaries and guarded forward correction"
)
references_app = typer.Typer(
    help="Independent canonical references, annotations and typed associations"
)


def run(operation: str, payload: Path | None, attribution: Path | None, apply: bool):

    data = json.loads(payload.read_text()) if payload else {}
    ctx = (
        Attribution(**json.loads(attribution.read_text()))
        if attribution
        else invocation_attribution()
    )
    writing = operation in WRITE_OPERATIONS
    if writing and (not apply or dry_run_requested()):
        raise typer.BadParameter(
            "write operation requires explicit --apply; use resolve/plan-correction for read-only preview"
        )
    if writing and ctx is None:
        raise typer.BadParameter(
            "write operation requires --attribution with explicit authenticated actor/service context"
        )
    with _tapdb_connection_for_env(
        Environment.target,
        app_username=ctx.actor_subject if ctx else "tapdb-read",
        attribution=ctx,
    ) as conn:
        with conn.session_scope(commit=writing) as session:
            result = execute_integrity_operation(session, operation, data)
    emit_document(result)


def _command(operation):
    def invoke(
        payload: Path | None = typer.Option(
            None, "--payload", exists=True, dir_okay=False
        ),
        attribution: Path | None = typer.Option(
            None, "--attribution", exists=True, dir_okay=False
        ),
        apply: bool = typer.Option(False, "--apply"),
    ):
        run(operation, payload, attribution, apply)

    invoke.__name__ = operation.replace("-", "_")
    return invoke


for _op in (
    "status",
    "boundary",
    "object-at",
    "graph-at",
    "plan-correction",
    "apply-correction",
    "audit",
):
    history_app.command(_op)(_command(_op))
for _op in ("resolve", "register", "annotate", "attach", "detach", "reconcile"):
    references_app.command(_op)(_command(_op))

adoption_app = typer.Typer(
    help="Reviewed TapDB 11 adoption using the native physical writer fence"
)


@adoption_app.command("provision-prefixes")
def adoption_prefixes(
    receipts_dir: Path = typer.Option(..., "--receipts-dir", exists=True, file_okay=False),
    recovery_family: Path = typer.Option(..., "--recovery-family", exists=True, dir_okay=False),
    receipt: Path = typer.Option(..., "--receipt"),
    apply: bool = typer.Option(False, "--apply"),
):
    """Plan or create absent generators for the exact two bundled adoption templates."""
    from daylily_tapdb.cli.db_config import get_db_config
    from daylily_tapdb.integrity_lifecycle import provision_adoption_prefixes
    from daylily_tapdb.migration_identity import write_json_receipt
    from daylily_tapdb.runtime_principal import operator_connection

    if receipt.exists() or not all(p.is_absolute() for p in (receipt, receipts_dir, recovery_family)):
        raise typer.BadParameter("Use absolute evidence paths and a new receipt")
    cfg = get_db_config()
    change = apply and not dry_run_requested()
    with operator_connection(cfg, isolation_level="REPEATABLE READ", read_only=not change) as conn:
        result = provision_adoption_prefixes(
            conn, cfg, receipts_dir=receipts_dir, apply=change,
            recovery_family=json.loads(recovery_family.read_text()),
        )
    write_json_receipt(receipt, result)
    emit_document({"receipt": str(receipt), "prefixes": result["prefixes"], "status": result["status"]})


def _adoption_config(hosted_config_identity: str | None, seed_config: Path | None):
    from daylily_tapdb.cli.db_config import get_db_config

    cfg = get_db_config()
    if hosted_config_identity is not None:
        cfg = dict(cfg, hosted_config_identity=hosted_config_identity)
    if seed_config is not None:
        if not seed_config.is_absolute():
            raise typer.BadParameter("Use an absolute target registry config")
        seed = get_db_config(config_path=str(seed_config))
        for key in ("client_id", "database_name", "database", "host", "port", "schema_name",
                    "engine_type", "domain_code", "owner_repo_name", "user", "issuance_profile"):
            if cfg[key] != seed[key]:
                raise typer.BadParameter("Seed configuration differs from the preserved target: " + key)
        for key in ("domain_registry_path", "prefix_ownership_registry_path"):
            cfg[key] = seed[key]
    return cfg


@adoption_app.command("plan")
def adoption_plan(
    output: Path = typer.Option(..., "--output"),
    hosted_config_identity: str | None = typer.Option(None, "--hosted-config-identity"),
    seed_config: Path | None = typer.Option(None, "--seed-config", exists=True, dir_okay=False),
    receipts_dir: Path = typer.Option(
        ..., "--receipts-dir", exists=True, file_okay=False
    ),
    recovery_family: Path | None = typer.Option(
        None, "--recovery-family", exists=True, dir_okay=False
    ),
):
    from daylily_tapdb.integrity_lifecycle import plan_adoption
    from daylily_tapdb.runtime_principal import operator_session

    if not output.is_absolute() or output.exists():
        raise typer.BadParameter("--output must be a new absolute receipt path")
    cfg = _adoption_config(hosted_config_identity, seed_config)
    with operator_session(cfg, isolation_level="REPEATABLE READ") as conn, conn.begin():
        plan = plan_adoption(
            conn,
            cfg,
            receipts_dir=receipts_dir,
            recovery_family=json.loads(recovery_family.read_text())
            if recovery_family
            else None,
        )
    with output.open("x") as f:
        json.dump(plan, f, indent=2, sort_keys=True, default=str)
    emit_document({"plan": str(output), "sha256": plan["sha256"]})


@adoption_app.command("apply")
def adoption_apply(
    plan: Path = typer.Option(..., "--plan", exists=True),
    hosted_config_identity: str | None = typer.Option(None, "--hosted-config-identity"),
    seed_config: Path | None = typer.Option(None, "--seed-config", exists=True, dir_okay=False),
    control_config: Path = typer.Option(..., "--control-config", exists=True),
    receipts_dir: Path = typer.Option(..., "--receipts-dir"),
    receipt: Path = typer.Option(..., "--receipt"),
    provider_contract: Path | None = typer.Option(
        None, "--provider-contract", exists=True, dir_okay=False
    ),
    apply: bool = typer.Option(False, "--apply"),
):

    from daylily_tapdb.cli.db_config import get_db_config
    from daylily_tapdb.integrity_lifecycle import adopt_integrity

    if not apply or dry_run_requested():
        raise typer.BadParameter(
            "explicit --apply required; inspect the separate plan first"
        )
    if not receipt.is_absolute() or receipt.exists() or not receipts_dir.is_absolute():
        raise typer.BadParameter(
            "--receipt must be a new absolute path; --receipts-dir must be absolute"
        )
    cfg = _adoption_config(hosted_config_identity, seed_config)
    control = get_db_config(config_path=str(control_config))
    result = adopt_integrity(
        cfg,
        control,
        plan=json.loads(plan.read_text()),
        receipts_dir=receipts_dir,
        provider_contract=(
            json.loads(provider_contract.read_text()) if provider_contract else None
        ),
    )
    with receipt.open("x") as f:
        json.dump(result, f, indent=2, sort_keys=True, default=str)
    emit_document(result)
