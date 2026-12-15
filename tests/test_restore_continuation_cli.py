"""Ensure plan and apply pass through distinct source and destination evidence."""

import json
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from daylily_tapdb.backup import verify
from daylily_tapdb.cli import backup, framework_app
from daylily_tapdb.cli.context import clear_cli_context


@pytest.mark.parametrize("command", ["restore-plan", "restore"])
def test_relocation_continuation_arguments(command, tmp_path, monkeypatch):
    cfg = tmp_path / "operator.yaml"
    cfg.write_text("meta: {}\ntarget: {}\n")
    source = tmp_path / "origin.json"
    source.write_text(json.dumps({"authority": "source"}))
    takeover = tmp_path / "takeover.json"
    takeover.write_text(json.dumps({"authority": "destination"}))
    monkeypatch.setattr(backup, "_resolve", lambda: ({}, {}))
    monkeypatch.setattr(backup, "_log", lambda *_: None)
    plan = verify.RestorePlan(
        backup_id="archive",
        mode=verify.MODE_ISOLATED,
        target_database="restored_history",
        target_schema="study",
        source_label="origin",
        required_confirm_target="origin",
        plan_fingerprint="reviewed",
    )
    if command == "restore-plan":
        action = Mock(return_value=plan)
        monkeypatch.setattr(verify, "plan_restore", action)
        extra = []
    else:
        action = Mock(
            return_value=verify.RestoreResult(
                plan.backup_id,
                plan.mode,
                plan.target_database,
                plan.target_schema,
                plan=plan,
            )
        )
        monkeypatch.setattr(verify, "restore_backup", action)
        extra = ["--plan-fingerprint", plan.plan_fingerprint]
    try:
        result = CliRunner().invoke(
            framework_app,
            [
                "--config",
                str(cfg),
                "--json",
                "backup",
                command,
                "--backup-id",
                plan.backup_id,
                "--target-database",
                plan.target_database,
                "--quarantine-receipt",
                str(source),
                "--destination-quarantine-receipt",
                str(takeover),
                "--resume-restore-receipt-id",
                "failed-import",
                *extra,
            ],
        )
    finally:
        clear_cli_context()
    assert result.exit_code == 0, (result.output, result.exception)
    action.assert_called_once()
    args = action.call_args.kwargs
    assert args["resume_restore_receipt_id"] == "failed-import"
    assert args["quarantine_receipt"] == {"authority": "source"}
    assert args["destination_quarantine_receipt"] == {"authority": "destination"}
    if command == "restore":
        assert args["plan_fingerprint"] == plan.plan_fingerprint
        assert not args["dry_run"]
