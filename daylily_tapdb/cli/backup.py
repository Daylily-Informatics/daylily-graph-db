"""``tapdb backup`` -- the operator-facing surface of the backup lifecycle.

Every command here is a thin adapter over ``daylily_tapdb.backup``. No command
builds a ``pg_dump`` invocation, reimplements a check, or writes a receipt: the
service does all of that, so the CLI and canonical GUI's HTML/JSON surfaces
cannot drift apart in what they actually do.

Exit codes follow the drift-check precedent:

* ``0`` the operation succeeded
* ``1`` the operation ran and reported findings (a failed check, a refused
  confirmation, a corrupt artifact)
* ``2`` the command could not run at all (no config, unreachable target)

That split matters for automation: ``1`` means "we looked and found a problem",
``2`` means "we never got far enough to look".
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, NoReturn, Optional

import typer
from cli_core_yo import ccyo_out

from daylily_tapdb.backup import service, verify
from daylily_tapdb.backup.errors import BackupError
from daylily_tapdb.backup.manifest import (
    BACKUP_CLASS_FULL,
    BACKUP_CLASS_PROVIDER_SNAPSHOT,
    BACKUP_CLASSES,
)
from daylily_tapdb.backup.receipts import SURFACE_CLI, Actor
from daylily_tapdb.cli.output import dry_run_requested as _dry_run_requested
from daylily_tapdb.cli.output import emit_document, json_requested

backup_app = typer.Typer(help="Backup and recovery lifecycle")

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_ERROR = 2


def _read_evidence(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    if not path.is_absolute():
        raise ValueError("Evidence paths must be absolute")
    from daylily_tapdb.identity_inventory import decode_identity_inventory

    # Source and quarantine documents embed the same table evidence format
    # as archived inventories. Share equal adjacent strings during decoding.
    payload = decode_identity_inventory(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Evidence must be a JSON object")
    # Each owning service validates its receipt format, hash and target.
    return payload


def _read_control_config(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    if not path.is_absolute() or not path.is_file():
        raise ValueError("Control config must be an existing absolute file")
    from daylily_tapdb.cli.db_config import get_db_config

    return get_db_config(config_path=path)


def _read_relocation(
    source: Path | None,
    control: Path | None,
    provider: Path | None,
    observer: Path | None = None,
    local_socket_dir: Path | None = None,
    map_eckman_operator: str | None = None,
    map_simulation_operator: str | None = None,
) -> verify.RelocationSource | None:
    if all(
        value is None
        for value in (
            source,
            control,
            provider,
            observer,
            local_socket_dir,
            map_eckman_operator,
            map_simulation_operator,
        )
    ):
        return None
    source_cfg = _read_control_config(source)
    control_cfg = _read_control_config(control)
    if source_cfg is None or control_cfg is None:
        raise ValueError(
            "Relocation requires both --source-config and --source-control-config"
        )
    if observer is not None and (
        not observer.is_absolute()
        or not observer.is_file()
        or observer.samefile(control)
        or observer.samefile(source)
    ):
        raise ValueError("Use a separate absolute --source-observer-config file")
    return verify.RelocationSource(
        source_cfg,
        control_cfg,
        _read_evidence(provider),
        observer,
        local_socket_dir,
        map_eckman_operator,
        map_simulation_operator,
    )


def _restore_inputs(
    recovery_path: Path | None, control_path: Path | None
) -> tuple[
    dict[str, Any], dict[str, Any], dict[str, Any] | None, dict[str, Any] | None
]:
    from daylily_tapdb.backup.historical import HISTORICAL_COPY
    from daylily_tapdb.cli.db_config import _backup_settings, _resolve_target

    try:
        source = _read_evidence(recovery_path)
        if source is not None and source.get("purpose") == HISTORICAL_COPY:
            cfg = _resolve_target(historical_copy=True)
            settings = _backup_settings(cfg, cfg["config_path"])
            if control_path is None or not control_path.is_absolute():
                raise ValueError("Historical copy requires an absolute control config")
            control = _resolve_target(config_path=control_path, historical_copy=True)
        else:
            cfg, settings = _resolve()
            control = _read_control_config(control_path)
        return cfg, settings, source, control
    except (ValueError, RuntimeError, OSError) as exc:
        _fail(f"Cannot resolve restore inputs: {exc}", code=EXIT_ERROR)


# ---------------------------------------------------------------------------
# Shared plumbing
# ---------------------------------------------------------------------------


def _resolve() -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve target config and backup settings, or exit 2.

    A missing or unusable config is an "could not run" condition, not a
    finding -- hence exit 2.
    """
    from daylily_tapdb.cli.db_config import get_backup_settings, get_db_config

    try:
        return get_db_config(), get_backup_settings()
    except Exception as exc:
        _fail(f"Cannot resolve TapDB target configuration: {exc}", code=EXIT_ERROR)


def _fail(message: str, *, code: int, detail: Optional[dict] = None) -> NoReturn:
    if json_requested():
        ccyo_out.emit_error_json("backup_error", message, detail)
    else:
        ccyo_out.error(message)
    raise typer.Exit(code)


def _emit(payload: dict[str, Any], *, human: Optional[str] = None) -> None:
    if json_requested():
        ccyo_out.emit_json(payload)
    elif human:
        ccyo_out.print_text(human)


def _render_checks(checks: list[dict[str, Any]]) -> str:
    symbols = {"pass": "✓", "fail": "✗", "warn": "!", "skip": "-"}
    return "\n".join(
        f"  {symbols.get(check['status'], '?')} {check['id']}: {check['detail']}"
        for check in checks
    )


def _actor() -> Actor:
    import os

    return Actor(surface=SURFACE_CLI, username=os.environ.get("USER") or None)


def _log(operation: str, details: str = "") -> None:
    """Append to the shared CLI operation log, best effort."""
    try:
        from daylily_tapdb.cli.db import _log_operation

        _log_operation("target", operation, details)
    except Exception:  # pragma: no cover - logging must never break a command
        pass


def _handle(exc: Exception) -> None:
    """Translate a service error into the right exit code.

    A ``BackupError`` means the subsystem looked and found a problem -- that is
    a finding (1). Anything else is an operational failure (2).
    """
    if isinstance(exc, BackupError):
        _fail(str(exc), code=EXIT_FINDINGS, detail=exc.to_payload())
    _fail(str(exc), code=EXIT_ERROR)


def _validate_class(value: str) -> str:
    normalized = str(value or "").strip().lower()
    if normalized not in BACKUP_CLASSES:
        raise typer.BadParameter(f"--class must be one of: {', '.join(BACKUP_CLASSES)}")
    return normalized


# ---------------------------------------------------------------------------
# Read-only commands
# ---------------------------------------------------------------------------


@backup_app.command("plan")
def backup_plan(
    backup_class: str = typer.Option(
        BACKUP_CLASS_FULL, "--class", help="Backup class to plan"
    ),
    strict: bool = typer.Option(
        False, "--strict", help="Treat schema drift as a blocking finding"
    ),
    source_contract: Annotated[
        Optional[Path],
        typer.Option(
            "--source-contract", help="Absolute reviewed historical source contract"
        ),
    ] = None,
    recovery_family: Annotated[
        Optional[Path],
        typer.Option(
            "--recovery-family", help="Absolute sealed recovery-family descriptor"
        ),
    ] = None,
) -> None:
    """Report what a backup would capture. Never writes anything."""
    resolved_class = _validate_class(backup_class)
    cfg, settings = _resolve()
    try:
        plan = service.plan_backup(
            cfg,
            settings,
            backup_class=resolved_class,
            strict_drift=strict,
            source_contract=_read_evidence(source_contract),
            recovery_family=_read_evidence(recovery_family),
        )
    except Exception as exc:
        _handle(exc)
        return

    payload = plan.to_payload()
    _emit(
        payload,
        human=(
            f"\nBackup plan for [bold]{plan.target_label}[/bold]\n"
            f"  class:   {plan.backup_class}\n"
            f"  storage: {plan.storage.get('uri')}\n"
            f"  tables:  {plan.would_capture.get('table_count', '?')}\n"
            + _render_checks(payload["checks"])
        ),
    )
    raise typer.Exit(EXIT_OK if plan.ok else EXIT_FINDINGS)


@backup_app.command("list")
def backup_list(
    backup_class: Optional[str] = typer.Option(
        None, "--class", help="Only list this backup class"
    ),
    limit: Optional[int] = typer.Option(
        None, "--limit", help="Maximum number of backups to list"
    ),
) -> None:
    """List backups discoverable for this target.

    An empty inventory is a valid answer, not an error -- exit 0.
    """
    resolved_class = _validate_class(backup_class) if backup_class else None
    cfg, settings = _resolve()
    try:
        listing = service.list_backups(
            cfg, settings, backup_class=resolved_class, limit=limit
        )
    except Exception as exc:
        _handle(exc)
        return

    payload = listing.to_payload()
    if json_requested():
        # Carry the same status block the canonical GUI exposes. Without it
        # the CLI is the one surface that cannot answer "is the backup schedule
        # healthy, and is the receipt chain intact" -- which is exactly what a
        # monitoring job asks. `status_context` is the shared implementation,
        # so the three surfaces cannot disagree about the answer.
        from daylily_tapdb.backup import views

        payload["status"] = views.status_context(cfg, settings)
        ccyo_out.emit_json(payload)
    elif not listing.entries:
        ccyo_out.print_text("No backups found for this target.")
    else:
        lines = [
            f"  {entry.backup_id}  {entry.backup_class:16} "
            f"{entry.created_at or '-'}  {entry.bytes} bytes"
            for entry in listing.entries
        ]
        ccyo_out.print_text("\n".join(lines))

    if listing.damaged and not json_requested():
        ccyo_out.warning(
            f"{len(listing.damaged)} backup(s) have an unreadable manifest: "
            + ", ".join(listing.damaged)
        )
    raise typer.Exit(EXIT_OK)


@backup_app.command("health")
def backup_health(
    human: bool = typer.Option(
        False, "--human", help="Print a readable summary instead of JSON"
    ),
) -> None:
    """Report whether this target is recoverable. Exit 0 means it is.

    **JSON on stdout by default, with no ``--json`` flag.** This is deliberate
    and load-bearing. ``--json`` is a *global* option, so it must precede the
    subcommand (``tapdb --json backup health``), but callers that append
    arguments after the subcommand -- Kahlo's ``run_tapdb_cli`` builds
    ``[..., "--config", path] + args`` -- would produce
    ``backup health --json`` and get ``Error: No such option``. Health is a
    machine-first command, so making JSON the default removes the trap
    entirely. ``--human`` opts into prose.

    **Needs no database.** Everything read is receipts, storage and config, so
    health still answers when the database is down -- which is exactly when
    someone is asking. Exit 2 therefore means config or storage could not be
    consulted; it never means "the database is down".

    Exit codes: ``0`` healthy (warnings allowed), ``1`` something is wrong,
    ``2`` health could not reach a verdict.
    """
    cfg, settings = _resolve()
    try:
        report = service.health_report(cfg, settings)
    except Exception as exc:
        # Even total failure emits parseable JSON on stdout. `_fail` would
        # write to stderr unless the global --json flag happened to be set,
        # and a consumer doing json.loads(stdout) would raise inside its own
        # integration rather than report a TapDB problem.
        emit_document(
            {
                "target_label": service.target_label(cfg),
                "status": "unavailable",
                "exit_code": EXIT_ERROR,
                "ok": False,
                "error": str(exc),
                "checks": [],
            }
        )
        raise typer.Exit(EXIT_ERROR) from exc

    payload = report.to_payload()
    if human and not json_requested():
        summary = f"{payload['target_label']}: {payload['status']}\n" + _render_checks(
            payload["checks"]
        )
        ccyo_out.print_text(summary)
    else:
        emit_document(payload)
    raise typer.Exit(report.exit_code)


@backup_app.command("verify")
def backup_verify(
    backup_id: Optional[str] = typer.Option(
        None, "--backup-id", help="Stored backup to verify"
    ),
    path: Optional[Path] = typer.Option(
        None, "--path", help="Verify a loose archive file instead"
    ),
    level: str = typer.Option(service.VERIFY_DEEP, "--level", help="quick or deep"),
) -> None:
    """Verify archive integrity and record the outcome in a receipt."""
    if not backup_id and not path:
        raise typer.BadParameter("Supply either --backup-id or --path")
    if level not in (service.VERIFY_QUICK, service.VERIFY_DEEP):
        raise typer.BadParameter("--level must be quick or deep")

    cfg, settings = _resolve()
    try:
        report = service.verify_backup(
            cfg,
            settings,
            backup_id=backup_id,
            path=path,
            level=level,
            actor=_actor(),
        )
    except Exception as exc:
        _handle(exc)
        return

    payload = report.to_payload()
    _emit(payload, human=_render_checks(payload["checks"]))
    if path is not None and not json_requested():
        # Say plainly what a loose-file check cannot cover.
        ccyo_out.warning(
            "Verifying a loose file checks readability only; without its "
            "manifest there is nothing to compare checksums or scope against."
        )
    raise typer.Exit(EXIT_OK if report.ok else EXIT_FINDINGS)


@backup_app.command("restore-plan")
def backup_restore_plan(
    backup_id: str = typer.Option(..., "--backup-id", help="Backup to stage"),
    mode: str = typer.Option(
        verify.MODE_ISOLATED, "--mode", help="isolated or in-place"
    ),
    target_database: Optional[str] = typer.Option(
        None, "--target-database", help="Restore into this database"
    ),
    target_schema: Optional[str] = typer.Option(
        None, "--target-schema", help="Rename the restored schema to this"
    ),
    allow_identity_mismatch: bool = typer.Option(
        False,
        "--allow-identity-mismatch",
        help="Proceed despite a domain/owner mismatch",
    ),
    allow_unknown_migrations: bool = typer.Option(
        False, "--allow-unknown-migrations", help="Proceed despite unknown migrations"
    ),
    allow_unclaimable_prefixes: bool = typer.Option(
        False,
        "--allow-unclaimable-prefixes",
        help="Proceed despite EUID prefixes this target cannot claim",
    ),
    writer_fence: Annotated[
        Optional[Path],
        typer.Option("--writer-fence", help="Absolute target writer-fence evidence"),
    ] = None,
    recovery_source: Annotated[
        Optional[Path],
        typer.Option(
            "--recovery-source",
            help="Absolute explicit recovery-purpose and source evidence",
        ),
    ] = None,
    control_config: Annotated[
        Optional[Path],
        typer.Option(
            "--control-config",
            help="Explicit existing absolute operator control config",
        ),
    ] = None,
    source_config: Annotated[
        Optional[Path],
        typer.Option(
            "--source-config",
            help="Absolute original operator config for a fenced relocation",
        ),
    ] = None,
    source_control_config: Annotated[
        Optional[Path],
        typer.Option(
            "--source-control-config",
            help="Absolute control config on the original server",
        ),
    ] = None,
    source_provider_contract: Annotated[
        Optional[Path],
        typer.Option(
            "--source-provider-contract",
            help="Absolute original Aurora or Compose observer contract",
        ),
    ] = None,
    source_observer_config: Annotated[
        Optional[Path],
        typer.Option(
            "--source-observer-config",
            help="Read-only administrator config on the original Compose control database",
        ),
    ] = None,
    source_local_socket_dir: Annotated[
        Optional[Path],
        typer.Option(
            "--source-local-socket-dir",
            help="Owner-private Unix socket directory for isolated local PostgreSQL 16.16 source proof",
        ),
    ] = None,
    map_eckman_operator: Annotated[
        Optional[str],
        typer.Option(
            "--map-eckman-operator",
            help="Only for the isolated Eckman PG16 move, eckman_app_operator:dayhoff",
        ),
    ] = None,
    map_simulation_operator: Annotated[
        Optional[str],
        typer.Option(
            "--map-simulation-operator",
            help="Only for the local Zebra simulation PG16 move, simulation_owner:dayhoff",
        ),
    ] = None,
    provider_contract: Annotated[
        Optional[Path],
        typer.Option("--provider-contract", help="Absolute Aurora provider contract"),
    ] = None,
    quarantine_receipt: Annotated[
        Optional[Path],
        typer.Option("--quarantine-receipt", help="Absolute source quarantine receipt"),
    ] = None,
    resume_restore_receipt_id: Annotated[
        Optional[str],
        typer.Option(
            "--resume-restore-receipt-id",
            help="Failed PG16 backup_restore receipt ID after the audit role lookup failure",
        ),
    ] = None,
    destination_quarantine_receipt: Annotated[
        Optional[Path],
        typer.Option(
            "--destination-quarantine-receipt",
            help="Absolute reviewed destination takeover receipt for audit continuation",
        ),
    ] = None,
    summary: Annotated[
        bool,
        typer.Option("--summary", help="Omit recovery evidence from the JSON plan."),
    ] = False,
) -> None:
    """Stage a restore and print exactly what it would do. Never mutates."""
    cfg, settings, source, control = _restore_inputs(recovery_source, control_config)
    options = _restore_options(
        mode=mode,
        target_database=target_database,
        target_schema=target_schema,
        allow_identity_mismatch=allow_identity_mismatch,
        allow_unknown_migrations=allow_unknown_migrations,
        allow_unclaimable_prefixes=allow_unclaimable_prefixes,
        keep_superseded=False,
    )
    try:
        plan = verify.plan_restore(
            cfg,
            settings,
            backup_id=backup_id,
            options=options,
            writer_fence=_read_evidence(writer_fence),
            recovery_source=source,
            control_cfg=control,
            provider_contract=_read_evidence(provider_contract),
            quarantine_receipt=_read_evidence(quarantine_receipt),
            resume_restore_receipt_id=resume_restore_receipt_id,
            destination_quarantine_receipt=_read_evidence(
                destination_quarantine_receipt
            ),
            relocation=_read_relocation(
                source_config,
                source_control_config,
                source_provider_contract,
                source_observer_config,
                source_local_socket_dir,
                map_eckman_operator,
                map_simulation_operator,
            ),
        )
    except Exception as exc:
        _handle(exc)
        return

    payload = plan.to_payload()
    if summary:
        payload.pop("recovery", None)
    steps = "\n".join(f"  {index}. {step}" for index, step in enumerate(plan.steps, 1))
    _emit(
        payload,
        human=(
            f"\nRestore plan for [bold]{plan.backup_id}[/bold]\n"
            f"  mode:     {plan.mode}\n"
            f"  database: {plan.target_database}\n"
            f"  schema:   {plan.target_schema}\n"
            f"  confirm:  {plan.required_confirm_target}\n"
            f"  finger:   {plan.plan_fingerprint}\n\nSteps:\n{steps}\n\nChecks:\n"
            + _render_checks(payload["checks"])
        ),
    )
    raise typer.Exit(EXIT_OK if plan.ok else EXIT_FINDINGS)


# ---------------------------------------------------------------------------
# Mutating commands
# ---------------------------------------------------------------------------


@backup_app.command("create")
def backup_create(
    backup_class: str = typer.Option(
        BACKUP_CLASS_FULL, "--class", help="Backup class to create"
    ),
    allow_drift: bool = typer.Option(
        False, "--allow-drift", help="Capture even though the schema has drifted"
    ),
    note: Optional[str] = typer.Option(
        None, "--note", help="Free-text note recorded in the manifest and receipt"
    ),
    existing_snapshot: Optional[str] = typer.Option(
        None,
        "--existing-snapshot",
        help="Record an existing provider snapshot instead of creating one",
    ),
    source_contract: Annotated[
        Optional[Path],
        typer.Option(
            "--source-contract", help="Absolute reviewed historical source contract"
        ),
    ] = None,
    recovery_family: Annotated[
        Optional[Path],
        typer.Option(
            "--recovery-family", help="Absolute sealed recovery-family descriptor"
        ),
    ] = None,
) -> dict[str, Any] | None:
    """Capture a backup. The database is only ever read."""
    resolved_class = _validate_class(backup_class)
    if existing_snapshot and resolved_class != BACKUP_CLASS_PROVIDER_SNAPSHOT:
        # Silently ignoring it would hand back a full logical backup while the
        # operator believes they recorded an existing cluster snapshot.
        raise typer.BadParameter(
            "--existing-snapshot only applies to "
            f"--class {BACKUP_CLASS_PROVIDER_SNAPSHOT}"
        )
    cfg, settings = _resolve()
    dry_run = _dry_run_requested()

    try:
        result = service.create_backup(
            cfg,
            settings,
            backup_class=resolved_class,
            dry_run=dry_run,
            allow_drift=allow_drift,
            note=note,
            actor=_actor(),
            existing_snapshot=existing_snapshot,
            source_contract=_read_evidence(source_contract),
            recovery_family=_read_evidence(recovery_family),
        )
    except Exception as exc:
        if not dry_run:
            _log("BACKUP_CREATE_FAILED", str(exc)[:200])
        _handle(exc)
        return

    payload = result.to_payload()
    ok = result.verify is None or result.verify.ok
    if dry_run and ok:
        return payload
    if not dry_run:
        _log("BACKUP_CREATE", f"{result.backup_id} -> {result.storage_prefix}")

    _emit(
        payload,
        human=(
            f"{'Would create' if dry_run else 'Created'} backup "
            f"[bold]{result.backup_id}[/bold]\n"
            f"  class:   {result.backup_class}\n"
            f"  storage: {result.storage_prefix}"
            + (
                "\n" + _render_checks(payload["verify"]["checks"])
                if dry_run and not ok
                else ""
            )
        ),
    )
    raise typer.Exit(EXIT_OK if ok else EXIT_FINDINGS)


def _restore_options(
    *,
    mode: str,
    target_database: Optional[str],
    target_schema: Optional[str],
    allow_identity_mismatch: bool,
    allow_unknown_migrations: bool,
    allow_unclaimable_prefixes: bool,
    keep_superseded: bool,
) -> verify.RestoreOptions:
    options = verify.RestoreOptions(
        mode=mode,
        target_database=target_database,
        target_schema=target_schema,
        allow_identity_mismatch=allow_identity_mismatch,
        allow_unknown_migrations=allow_unknown_migrations,
        allow_unclaimable_prefixes=allow_unclaimable_prefixes,
        keep_superseded=keep_superseded,
    )
    try:
        options.normalized_mode()
        options.validated_target_database()
        options.validated_target_schema()
    except Exception as exc:
        raise typer.BadParameter(str(exc)) from exc
    return options


@backup_app.command("restore")
def backup_restore(
    backup_id: str = typer.Option(..., "--backup-id", help="Backup to restore"),
    mode: str = typer.Option(
        verify.MODE_ISOLATED, "--mode", help="isolated or in-place"
    ),
    target_database: Optional[str] = typer.Option(
        None, "--target-database", help="Restore into this database"
    ),
    target_schema: Optional[str] = typer.Option(
        None, "--target-schema", help="Rename the restored schema to this"
    ),
    confirm_target: Optional[str] = typer.Option(
        None,
        "--confirm-target",
        help="Typed target label; required for an in-place restore",
    ),
    plan_fingerprint: Optional[str] = typer.Option(
        None,
        "--plan-fingerprint",
        help="Fingerprint from restore-plan; refuses if state has changed since",
    ),
    allow_identity_mismatch: bool = typer.Option(
        False,
        "--allow-identity-mismatch",
        help="Proceed despite a domain/owner mismatch",
    ),
    allow_unknown_migrations: bool = typer.Option(
        False, "--allow-unknown-migrations", help="Proceed despite unknown migrations"
    ),
    allow_unclaimable_prefixes: bool = typer.Option(
        False,
        "--allow-unclaimable-prefixes",
        help="Proceed despite EUID prefixes this target cannot claim",
    ),
    keep_superseded: bool = typer.Option(
        False,
        "--keep-superseded",
        help="Keep the replaced schema after an in-place restore",
    ),
    writer_fence: Annotated[
        Optional[Path],
        typer.Option(
            "--writer-fence",
            help="Absolute receipt proving the existing target is writer-fenced",
        ),
    ] = None,
    recovery_source: Annotated[
        Optional[Path],
        typer.Option(
            "--recovery-source",
            help="Absolute final fenced source evidence or explicit isolated-rehearsal purpose",
        ),
    ] = None,
    control_config: Annotated[
        Optional[Path],
        typer.Option(
            "--control-config",
            help="Explicit existing absolute operator control config",
        ),
    ] = None,
    source_config: Annotated[
        Optional[Path],
        typer.Option(
            "--source-config",
            help="Absolute original operator config for a fenced relocation",
        ),
    ] = None,
    source_control_config: Annotated[
        Optional[Path],
        typer.Option(
            "--source-control-config",
            help="Absolute control config on the original server",
        ),
    ] = None,
    source_provider_contract: Annotated[
        Optional[Path],
        typer.Option(
            "--source-provider-contract",
            help="Absolute original Aurora or Compose observer contract",
        ),
    ] = None,
    source_observer_config: Annotated[
        Optional[Path],
        typer.Option(
            "--source-observer-config",
            help="Read-only administrator config on the original Compose control database",
        ),
    ] = None,
    source_local_socket_dir: Annotated[
        Optional[Path],
        typer.Option(
            "--source-local-socket-dir",
            help="Owner-private Unix socket directory for isolated local PostgreSQL 16.16 source proof",
        ),
    ] = None,
    map_eckman_operator: Annotated[
        Optional[str],
        typer.Option(
            "--map-eckman-operator",
            help="Only for the isolated Eckman PG16 move, eckman_app_operator:dayhoff",
        ),
    ] = None,
    map_simulation_operator: Annotated[
        Optional[str],
        typer.Option(
            "--map-simulation-operator",
            help="Only for the local Zebra simulation PG16 move, simulation_owner:dayhoff",
        ),
    ] = None,
    provider_contract: Annotated[
        Optional[Path],
        typer.Option("--provider-contract", help="Absolute Aurora provider contract"),
    ] = None,
    quarantine_receipt: Annotated[
        Optional[Path],
        typer.Option("--quarantine-receipt", help="Absolute source quarantine receipt"),
    ] = None,
    resume_restore_receipt_id: Annotated[
        Optional[str],
        typer.Option(
            "--resume-restore-receipt-id",
            help="Failed PG16 backup_restore receipt ID after the audit role lookup failure",
        ),
    ] = None,
    destination_quarantine_receipt: Annotated[
        Optional[Path],
        typer.Option(
            "--destination-quarantine-receipt",
            help="Absolute reviewed destination takeover receipt for audit continuation",
        ),
    ] = None,
    summary: Annotated[
        bool, typer.Option("--summary", help="Omit plan.recovery from the JSON result.")
    ] = False,
) -> dict[str, Any] | None:
    """Restore a backup.

    ``--mode isolated`` (the default) restores into a separate database and
    leaves live data untouched. ``--mode in-place`` replaces the configured
    schema and requires the typed confirmation label.
    """
    options = _restore_options(
        mode=mode,
        target_database=target_database,
        target_schema=target_schema,
        allow_identity_mismatch=allow_identity_mismatch,
        allow_unknown_migrations=allow_unknown_migrations,
        allow_unclaimable_prefixes=allow_unclaimable_prefixes,
        keep_superseded=keep_superseded,
    )
    if keep_superseded and options.normalized_mode() != verify.MODE_IN_PLACE:
        # Only in-place supersedes a schema; accepting this silently would
        # promise to keep something that is never created.
        raise typer.BadParameter("--keep-superseded only applies to --mode in-place")
    cfg, settings, source, control = _restore_inputs(recovery_source, control_config)
    dry_run = _dry_run_requested()

    try:
        result = verify.restore_backup(
            cfg,
            settings,
            backup_id=backup_id,
            options=options,
            confirm_target=confirm_target,
            plan_fingerprint=plan_fingerprint,
            dry_run=dry_run,
            actor=_actor(),
            writer_fence=_read_evidence(writer_fence),
            recovery_source=source,
            control_cfg=control,
            provider_contract=_read_evidence(provider_contract),
            quarantine_receipt=_read_evidence(quarantine_receipt),
            resume_restore_receipt_id=resume_restore_receipt_id,
            destination_quarantine_receipt=_read_evidence(
                destination_quarantine_receipt
            ),
            relocation=_read_relocation(
                source_config,
                source_control_config,
                source_provider_contract,
                source_observer_config,
                source_local_socket_dir,
                map_eckman_operator,
                map_simulation_operator,
            ),
        )
    except Exception as exc:
        if not dry_run:
            _log("BACKUP_RESTORE_FAILED", f"{backup_id}: {str(exc)[:180]}")
        _handle(exc)
        return

    payload = result.to_payload()
    if (dry_run or summary) and payload.get("plan") is not None:
        # Only the output changes. The service fingerprint and journal always
        # use complete recovery evidence.
        payload["plan"] = {
            key: value for key, value in payload["plan"].items() if key != "recovery"
        }
    if dry_run:
        if result.ok:
            return payload
    else:
        _log(
            "BACKUP_RESTORE",
            f"{backup_id} -> {result.target_database}/{result.target_schema}",
        )

    _emit(
        payload,
        human=(
            f"{'Would restore' if dry_run else 'Restored'} "
            f"[bold]{backup_id}[/bold]\n"
            f"  mode:     {result.mode}\n"
            f"  database: {result.target_database}\n"
            f"  schema:   {result.target_schema}\n"
            + (
                f"  safety:   {result.safety_backup_id}\n"
                if result.safety_backup_id
                else ""
            )
            + _render_checks(payload["checks"])
        ),
    )
    if result.quarantined and not json_requested():
        ccyo_out.warning(
            "Post-restore verification failed; the restored database has been "
            "retained and flagged quarantined for inspection."
        )
    raise typer.Exit(EXIT_OK if result.ok else EXIT_FINDINGS)


@backup_app.command("prune")
def backup_prune(
    apply_changes: bool = typer.Option(
        False, "--apply", help="Actually delete. Without this, nothing is removed."
    ),
    confirm_target: Optional[str] = typer.Option(
        None, "--confirm-target", help="Type the target label to confirm --apply"
    ),
    release: Optional[list[str]] = typer.Option(
        None, "--release", help="Disable one releasable hold (repeatable)"
    ),
    ignore_damaged: bool = typer.Option(
        False, "--ignore-damaged", help="Proceed despite unreadable manifests"
    ),
    allow_delete_markers: bool = typer.Option(
        False,
        "--allow-delete-markers",
        help="Proceed on a versioned bucket, where deleting reclaims nothing",
    ),
    allow_unknown_reclaim: bool = typer.Option(
        False,
        "--allow-unknown-reclaim",
        help="Proceed when deletion capability cannot be determined",
    ),
    allow_bulk: bool = typer.Option(
        False, "--allow-bulk", help="Proceed past the bulk-delete ceiling"
    ),
) -> dict[str, Any] | None:
    """Delete backups that no retention rule protects.

    **Dry run is the default.** Without ``--apply`` this prints what would go
    and deletes nothing, and writes no receipt -- a plan is a read, and filling
    the audit trail with reads would bury the writes.

    Deleting requires ``--apply`` *and* the typed target label, the same one an
    in-place restore demands. The global ``--dry-run`` vetoes ``--apply``, so a
    scheduled run wrapped in it cannot delete whatever else is on the line.

    A backup is removed only when **no** rule protects it. Nothing is ever
    selected for deletion; things fail to be held. Human output lists every
    *retained* backup with the holds keeping it -- "why is this still here" is
    as operationally important as "what would go", and it is the only way to
    watch a rule actually working.

    Exit codes: ``0`` planned or applied cleanly, ``1`` a gate refused or a
    deletion failed, ``2`` could not run.
    """
    from daylily_tapdb.backup import prune as prune_mod

    released = tuple(release or ())
    for hold in released:
        if hold not in prune_mod.RELEASABLE_HOLDS:
            raise typer.BadParameter(
                f"--release must be one of: {', '.join(prune_mod.RELEASABLE_HOLDS)}"
            )

    cfg, settings = _resolve()

    # The framework's --dry-run is a veto, never merely advisory. A scheduled
    # invocation wrapped in it must not delete because someone also passed
    # --apply in the same command line.
    dry_run = _dry_run_requested()
    wants_apply = apply_changes and not dry_run

    try:
        result = prune_mod.prune_backups(
            cfg,
            settings,
            apply=wants_apply,
            confirm_target=confirm_target,
            released=released,
            ignore_damaged=ignore_damaged,
            allow_delete_markers=allow_delete_markers,
            allow_unknown_reclaim=allow_unknown_reclaim,
            allow_bulk=allow_bulk,
            actor=_actor(),
        )
    except Exception as exc:
        _handle(exc)
        return

    payload = result.to_payload()
    if dry_run and result.ok:
        return payload
    plan = result.plan

    if json_requested():
        ccyo_out.emit_json(payload)
    else:
        lines: list[str] = []
        if result.reconciled:
            lines.append(
                f"Reconciled {len(result.reconciled)} interrupted prune(s): "
                + ", ".join(result.reconciled)
            )
        lines.append(f"Target: {plan.target_label}   keep_last: {plan.keep_last}")
        lines.append("")
        lines.append(f"Retained ({len(plan.retained)}):")
        for item in plan.retained:
            lines.append(
                f"  {item.backup_id}  {item.backup_class:16} "
                f"held by: {', '.join(sorted(item.holds))}"
            )
        lines.append("")
        verb = "Deleted" if not result.dry_run else "Would delete"
        lines.append(f"{verb} ({len(plan.deletable)}):")
        for item in plan.deletable:
            lines.append(
                f"  {item.backup_id}  {item.backup_class:16} {item.bytes} bytes"
            )
        if not plan.deletable:
            lines.append("  (nothing)")
        if plan.excluded:
            lines.append("")
            lines.append(f"Not this target's ({len(plan.excluded)}), never ranked:")
            for item in plan.excluded:
                lines.append(f"  {item.get('backup_id')}  {item.get('reason')}")
        if result.dry_run:
            lines.append("")
            lines.append(
                "Dry run -- nothing was deleted. Re-run with --apply "
                f'--confirm-target "{plan.target_label}" to proceed.'
            )
        ccyo_out.print_text("\n".join(lines))

    for gate in plan.blocking:
        if not json_requested():
            ccyo_out.error(f"{gate.id}: {gate.detail}")

    if not result.dry_run:
        _log("backup-prune", f"applied deletable={len(plan.deletable)}")
    raise typer.Exit(EXIT_OK if result.ok else EXIT_FINDINGS)


@backup_app.command("rehearse")
def backup_rehearse(
    backup_id: str = typer.Option(..., "--backup-id", help="Backup to rehearse"),
    keep: bool = typer.Option(
        False, "--keep", help="Keep the rehearsal database for inspection"
    ),
) -> dict[str, Any] | None:
    """Restore into a throwaway database and prove the backup verifies.

    Live data is never touched. Evidence is written to storage even when the
    rehearsal fails -- that is the case worth having a record of.
    """
    cfg, settings = _resolve()
    dry_run = _dry_run_requested()

    try:
        evidence = verify.rehearse_restore(
            cfg,
            settings,
            backup_id=backup_id,
            keep=keep,
            dry_run=dry_run,
            actor=_actor(),
        )
    except Exception as exc:
        if not dry_run:
            _log("BACKUP_REHEARSE_FAILED", f"{backup_id}: {str(exc)[:180]}")
        _handle(exc)
        return

    payload = evidence.to_payload()
    if dry_run and evidence.ok:
        return payload
    if not dry_run:
        _log(
            "BACKUP_REHEARSE",
            f"{backup_id} -> {evidence.database} ok={evidence.ok}",
        )

    _emit(
        payload,
        human=(
            f"Rehearsal {'planned' if dry_run else 'complete'} for "
            f"[bold]{backup_id}[/bold]\n"
            f"  database: {evidence.database}\n"
            f"  evidence: {evidence.evidence_key or '(not written)'}\n"
            + _render_checks(payload["checks"])
        ),
    )
    raise typer.Exit(EXIT_OK if evidence.ok else EXIT_FINDINGS)


__all__ = ["EXIT_ERROR", "EXIT_FINDINGS", "EXIT_OK", "backup_app"]
