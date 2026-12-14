"""Command for reviewed, typed, in-place migrations."""

from __future__ import annotations

from pathlib import Path

import typer
from cli_core_yo import ccyo_out

from daylily_tapdb.backup.service import target_label
from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.cli.identity import _fail, _read, _resolve
from daylily_tapdb.cli.issuance import announce_issuance
from daylily_tapdb.cli.output import dry_run_requested, emit_document
from daylily_tapdb.cli.sequences import _observer_scope, _validate_observer_options
from daylily_tapdb.migration_identity import write_json_receipt
from daylily_tapdb.runtime_principal import operator_connection, operator_session
from daylily_tapdb.typed_migrations import (
    MigrationRequest,
    apply_typed_migration,
    plan_typed_migration,
)


def typed_migration(
    descriptor: Path = typer.Option(..., help="Absolute JSON typed descriptor"),
    receipt: Path = typer.Option(..., help="New absolute output file"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Inspect compatibility and plan the change"
    ),
    apply: bool = typer.Option(False, "--apply", help="Apply reviewed M-2 change"),
    preflight_receipt: Path | None = typer.Option(None),
    minimum_evidence: str = typer.Option("declared"),
    recovery_point: Path | None = typer.Option(
        None, help="Approved recovery point and procedure"
    ),
    receipts_dir: Path | None = typer.Option(None),
    recovery_family: Path | None = typer.Option(None),
    provider_contract: Path | None = typer.Option(None),
    sequence_mappings: Path | None = typer.Option(None),
    control_config: Path | None = typer.Option(None),
    observer_config: Path | None = typer.Option(None),
) -> None:
    """Inspect M-1 compatibility or apply reviewed M-2 nullable-column DDL."""
    try:
        if (
            (dry_run or dry_run_requested()) == apply
            or not receipt.is_absolute()
            or receipt.exists()
            or not receipt.parent.is_dir()
        ):
            raise ValueError(
                "Choose --dry-run or --apply and a new absolute --receipt path"
            )
        cfg, target = _resolve(sequence_mappings)
        provider = _read(provider_contract) if provider_contract else None
        request = MigrationRequest(
            target,
            _read(descriptor),
            receipts_dir,
            _read(recovery_point) if recovery_point else None,
            provider,
            _read(recovery_family) if recovery_family else None,
            minimum_evidence,
            target_label(cfg),
        )
        if dry_run or dry_run_requested():
            if preflight_receipt:
                raise ValueError("Reviewed plans are for --apply only")
            with operator_connection(
                cfg, isolation_level="REPEATABLE READ", read_only=True
            ) as conn:
                result = plan_typed_migration(conn, request)
        else:
            if (
                not preflight_receipt
                or not control_config
                or not control_config.is_absolute()
            ):
                raise ValueError(
                    "--apply needs --preflight-receipt and absolute --control-config"
                )
            _validate_observer_options(
                observer_config, control_config, provider_contract
            )
            control_cfg = dict(get_db_config(config_path=control_config))
            with (
                _observer_scope(observer_config, cfg, control_cfg, provider),
                operator_session(cfg, isolation_level="REPEATABLE READ") as conn,
                operator_session(
                    control_cfg, isolation_level="REPEATABLE READ"
                ) as control,
            ):
                result = apply_typed_migration(
                    conn, request, _read(preflight_receipt), control_connection=control
                )
        try:
            write_json_receipt(receipt, result)
            emit_document(result)
            if not apply:
                announce_issuance(cfg)
        except Exception as exc:
            if apply:
                ccyo_out.emit_error_json(
                    "typed_migration_committed_output_error",
                    "Typed migration committed and writer fence released. "
                    "Could not publish the result. Use the original recovery journal. "
                    "Do not replay apply.",
                    details={
                        "status": result["status"],
                        "recovery_receipt_id": result["recovery_receipt_id"],
                        "release_sha256": result["release_sha256"],
                        "error_type": type(exc).__name__,
                    },
                )
                raise SystemExit(2) from exc
            raise
    except Exception as exc:
        _fail(exc)
