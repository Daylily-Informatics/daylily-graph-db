"""The ``tapdb backup`` CLI: registry policy, exit codes, and adapter shape.

Two properties matter most here and neither is about output formatting:

* the registry policy is enforced at *registration*, so a mistake breaks the
  whole CLI at import rather than when the command runs; and
* the commands must stay thin -- a surface that reimplements a check is a
  surface that can disagree with the other two.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from typer import rich_utils
from typer.testing import CliRunner

from daylily_tapdb.backup import prune, service, verify
from daylily_tapdb.backup.errors import BackupNotFoundError
from daylily_tapdb.cli import app, backup, framework_app
from daylily_tapdb.cli.backup import EXIT_ERROR, EXIT_FINDINGS, EXIT_OK

runner = CliRunner()


@pytest.fixture(autouse=True)
def _no_context_leak(monkeypatch: pytest.MonkeyPatch):
    """Reset CLI context and keep text-contract assertions capture-safe.

    Several tests here invoke the CLI with a deliberately missing config to
    check exit codes. That selection is global state, and without this it
    leaks into the next module -- whose module-scoped fixtures are set up
    before any function-scoped context fixture can correct it.

    GitHub Actions sets ``GITHUB_ACTIONS``, which makes Typer force Rich
    terminal styling even inside ``CliRunner``'s captured non-TTY streams.
    That injects ANSI sequences into the option text asserted below. The
    commands remain Rich-capable for users; only this test capture is plain.
    """
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", False)
    from daylily_tapdb.cli.context import clear_cli_context

    clear_cli_context()
    yield
    clear_cli_context()


BACKUP_COMMANDS = (
    "plan",
    "create",
    "verify",
    "list",
    "restore-plan",
    "restore",
    "rehearse",
    "health",
    "prune",
)


# ---------------------------------------------------------------------------
# registry policy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", BACKUP_COMMANDS)
def test_backup_command_contract(name):
    registration = framework_app.registry.get_command(("backup", name))
    assert registration is not None
    previewable = name in {"create", "restore", "rehearse", "prune"}
    assert registration.policy.supports_json
    assert not registration.policy.supports_jsonl
    # Verification writes an immutable receipt even when reading a loose archive.
    assert registration.policy.mutates_state is (previewable or name == "verify")
    assert registration.supports_dry_run is previewable
    assert registration.policy.interactive is (name == "restore")
    if previewable:
        assert registration.policy.long_running


@pytest.fixture
def framework_args(monkeypatch, tmp_path):
    config = tmp_path / "test.yaml"
    config.write_text("meta: {}\ntarget: {}\n", encoding="utf-8")
    monkeypatch.setattr(backup, "_resolve", lambda: ({}, {}))
    monkeypatch.setattr(
        backup, "_log", lambda *_: pytest.fail("unexpected operation log")
    )
    return ["--config", str(config)]


def test_restore_preview_keeps_fingerprint_and_excludes_private_evidence(
    framework_args, monkeypatch, tmp_path
):
    evidence = {"purpose": "isolated_rehearsal"}
    source = tmp_path / "recovery.json"
    source.write_text(json.dumps(evidence), encoding="utf-8")
    plan = verify.RestorePlan(
        backup_id="archive",
        mode=verify.MODE_ISOLATED,
        target_database="isolated",
        target_schema="study",
        source_label="original",
        required_confirm_target="original",
        plan_fingerprint="reviewed",
        recovery={"recovery_source": evidence, "writer_fence": {"proof": "private"}},
    )
    restore = Mock(
        return_value=verify.RestoreResult(
            plan.backup_id,
            plan.mode,
            plan.target_database,
            plan.target_schema,
            dry_run=True,
            plan=plan,
        )
    )
    monkeypatch.setattr(verify, "restore_backup", restore)
    result = runner.invoke(
        framework_app,
        [
            *framework_args,
            "--json",
            "--dry-run",
            "backup",
            "restore",
            "--backup-id",
            plan.backup_id,
            "--target-database",
            plan.target_database,
            "--recovery-source",
            str(source),
        ],
    )
    assert result.exit_code == EXIT_OK, result.output
    restore.assert_called_once()
    assert restore.call_args.kwargs["dry_run"] is True
    assert restore.call_args.kwargs["recovery_source"] == evidence
    preview = json.loads(result.stdout)
    assert preview["plan"]["plan_fingerprint"] == plan.plan_fingerprint
    assert "recovery" not in preview["plan"]
    assert "private" not in result.output


def test_prune_global_preview_overrides_apply(framework_args, monkeypatch):
    operation = Mock(
        return_value=prune.PruneResult(
            "preview", "target", True, prune.PrunePlan("target", keep_last=1)
        )
    )
    monkeypatch.setattr(prune, "prune_backups", operation)
    result = runner.invoke(
        framework_app,
        [*framework_args, "--json", "--dry-run", "backup", "prune", "--apply"],
    )
    assert result.exit_code == EXIT_OK, result.output
    operation.assert_called_once()
    assert operation.call_args.kwargs["apply"] is False
    assert json.loads(result.stdout)["dry_run"] is True


def test_failed_create_preview_keeps_findings_status(framework_args, monkeypatch):
    report = service.VerifyReport(
        "archive", "plan", [service.CheckResult("schema.present", "fail", "missing")]
    )
    create = Mock(
        return_value=service.BackupResult(
            "archive", "full", "prefix", verify=report, dry_run=True
        )
    )
    monkeypatch.setattr(service, "create_backup", create)
    result = runner.invoke(
        framework_app, [*framework_args, "--json", "--dry-run", "backup", "create"]
    )
    assert result.exit_code == EXIT_FINDINGS, result.output
    create.assert_called_once()
    assert create.call_args.kwargs["dry_run"] is True
    assert json.loads(result.stdout)["verify"] == report.to_payload()


def test_verify_rejects_preview_and_reports_native_errors_on_stderr(
    framework_args, monkeypatch
):
    operation = Mock(side_effect=BackupNotFoundError("archive missing"))
    monkeypatch.setattr(service, "verify_backup", operation)
    command = ["backup", "verify", "--backup-id", "archive"]
    preview = runner.invoke(
        framework_app, [*framework_args, "--json", "--dry-run", *command]
    )
    assert preview.exit_code == EXIT_ERROR, preview.output
    assert json.loads(preview.stderr)["error"]["code"] == "contract_violation"
    operation.assert_not_called()

    applied = runner.invoke(framework_app, [*framework_args, "--json", *command])
    assert applied.exit_code == EXIT_FINDINGS, applied.output
    assert applied.stdout == ""
    assert json.loads(applied.stderr)["error"]["details"]["error"] == "backup_not_found"
    operation.assert_called_once()
    assert operation.call_args.kwargs["actor"].surface == backup.SURFACE_CLI


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_health_always_emits_one_machine_result(framework_args, monkeypatch, flags):
    report = service.HealthReport("target", unavailable=["storage"])
    monkeypatch.setattr(service, "health_report", lambda *_: report)
    result = runner.invoke(
        framework_app,
        [*framework_args, *flags, "backup", "health", *(["--human"] if flags else [])],
    )
    assert result.exit_code == EXIT_ERROR, result.output
    assert json.loads(result.stdout) == report.to_payload()


# ---------------------------------------------------------------------------
# help surface
# ---------------------------------------------------------------------------


def test_backup_group_is_reachable():
    result = runner.invoke(app, ["backup", "--help"])

    assert result.exit_code == 0
    for name in BACKUP_COMMANDS:
        assert name in result.output


@pytest.mark.parametrize("name", BACKUP_COMMANDS)
def test_each_command_has_help(name):
    result = runner.invoke(app, ["backup", name, "--help"])

    assert result.exit_code == 0


def test_restore_help_documents_the_confirmation_and_modes():
    result = runner.invoke(app, ["backup", "restore", "--help"])
    text = result.output

    assert "--confirm-target" in text
    assert "--mode" in text
    assert "--plan-fingerprint" in text
    assert "--keep-superseded" in text


def test_create_help_documents_the_backup_classes():
    result = runner.invoke(app, ["backup", "create", "--help"])

    assert "--class" in result.output
    assert "--allow-drift" in result.output


# ---------------------------------------------------------------------------
# argument validation
# ---------------------------------------------------------------------------


def test_an_unknown_backup_class_is_rejected(tmp_path: Path):
    result = runner.invoke(
        app, ["--config", str(tmp_path / "c.yaml"), "backup", "plan", "--class", "nope"]
    )

    assert result.exit_code != EXIT_OK
    assert "--class must be one of" in f"{result.output}{result.exception or ''}"


def test_verify_requires_a_target(tmp_path: Path):
    result = runner.invoke(
        app, ["--config", str(tmp_path / "c.yaml"), "backup", "verify"]
    )

    assert result.exit_code != EXIT_OK
    assert "--backup-id or --path" in f"{result.output}{result.exception or ''}"


def test_an_unknown_verify_level_is_rejected(tmp_path: Path):
    result = runner.invoke(
        app,
        [
            "--config",
            str(tmp_path / "c.yaml"),
            "backup",
            "verify",
            "--backup-id",
            "x",
            "--level",
            "medium",
        ],
    )

    assert result.exit_code != EXIT_OK


def test_existing_snapshot_requires_the_matching_class(tmp_path: Path):
    """Silently ignoring it would produce the wrong kind of backup.

    An operator who forgets `--class provider-snapshot` would otherwise get a
    full logical dump while believing they had recorded a cluster snapshot.
    """
    result = runner.invoke(
        app,
        [
            "--config",
            str(tmp_path / "c.yaml"),
            "backup",
            "create",
            "--existing-snapshot",
            "snap-123",
        ],
    )

    assert result.exit_code != EXIT_OK
    text = f"{result.output}{result.exception or ''}"
    assert "--existing-snapshot only applies to" in text


def test_existing_snapshot_is_accepted_with_the_right_class(tmp_path: Path):
    result = runner.invoke(
        app,
        [
            "--config",
            str(tmp_path / "c.yaml"),
            "backup",
            "create",
            "--class",
            "provider-snapshot",
            "--existing-snapshot",
            "snap-123",
        ],
    )

    # It gets past option validation and fails later on the missing config.
    assert "--existing-snapshot only applies to" not in (
        f"{result.output}{result.exception or ''}"
    )


def test_keep_superseded_requires_in_place(tmp_path: Path):
    # Only in-place supersedes a schema; accepting this for isolated would
    # promise to keep something that is never created.
    result = runner.invoke(
        app,
        [
            "--config",
            str(tmp_path / "c.yaml"),
            "backup",
            "restore",
            "--backup-id",
            "x",
            "--keep-superseded",
        ],
    )

    assert result.exit_code != EXIT_OK
    assert "--keep-superseded only applies to" in (
        f"{result.output}{result.exception or ''}"
    )


def test_keep_superseded_is_accepted_for_in_place(tmp_path: Path):
    result = runner.invoke(
        app,
        [
            "--config",
            str(tmp_path / "c.yaml"),
            "backup",
            "restore",
            "--backup-id",
            "x",
            "--mode",
            "in-place",
            "--keep-superseded",
        ],
    )

    assert "--keep-superseded only applies to" not in (
        f"{result.output}{result.exception or ''}"
    )


def test_a_hostile_target_database_is_rejected_before_anything_runs(tmp_path: Path):
    result = runner.invoke(
        app,
        [
            "--config",
            str(tmp_path / "c.yaml"),
            "backup",
            "restore",
            "--backup-id",
            "x",
            "--target-database",
            "evil'; DROP DATABASE postgres; --",
        ],
    )

    assert result.exit_code != EXIT_OK


# ---------------------------------------------------------------------------
# exit codes
# ---------------------------------------------------------------------------


def test_a_missing_config_exits_two_not_one(tmp_path: Path):
    """Exit 2 means "could not run"; exit 1 means "ran and found a problem".

    Automation depends on the distinction -- a monitoring job should page on a
    corrupt backup, not on a misconfigured runner.
    """
    result = runner.invoke(
        app, ["--config", str(tmp_path / "absent.yaml"), "backup", "list"]
    )

    assert result.exit_code == EXIT_ERROR


def test_exit_codes_are_the_documented_three():
    assert (EXIT_OK, EXIT_FINDINGS, EXIT_ERROR) == (0, 1, 2)


# ---------------------------------------------------------------------------
# thin-adapter contract
# ---------------------------------------------------------------------------


def _imported_modules(path: Path) -> set[str]:
    """Return every module name imported by a file, via AST.

    Substring searching would match prose -- these modules' docstrings discuss
    exactly the imports they promise not to have.
    """
    import ast

    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
            names.add(node.module)
    return names


def test_the_cli_never_shells_out_itself():
    # The CLI must go through the service, which goes through engine.py. A
    # surface that builds its own pg_dump is a surface that can drift from
    # the other two.
    imported = _imported_modules(Path("daylily_tapdb/cli/backup.py"))

    assert "subprocess" not in imported
    assert "daylily_tapdb.backup.engine" not in imported


def test_the_cli_delegates_to_the_shared_service():
    import daylily_tapdb.cli.backup as cli_backup

    assert cli_backup.service.__name__ == "daylily_tapdb.backup.service"
    assert cli_backup.verify.__name__ == "daylily_tapdb.backup.verify"


def test_the_service_layer_stays_free_of_typer():
    from daylily_tapdb.backup import service, verify

    for module in (service, verify):
        assert "typer" not in _imported_modules(Path(module.__file__))


# ---------------------------------------------------------------------------
# legacy deprecation
# ---------------------------------------------------------------------------


def test_legacy_backup_warns_and_names_its_replacement():
    from daylily_tapdb.cli import db as db_mod

    messages: list[str] = []

    class _Out:
        @staticmethod
        def warning(message):
            messages.append(message)

    original = db_mod.ccyo_out
    db_mod.ccyo_out = _Out()
    try:
        db_mod._warn_legacy_backup_command(
            "tapdb db data backup", "tapdb backup create", reason="it is incomplete"
        )
    finally:
        db_mod.ccyo_out = original

    assert messages
    assert "DEPRECATED" in messages[0]
    assert "tapdb backup create" in messages[0]
    # The notice must say *why*, so it is actionable rather than nagging.
    assert "it is incomplete" in messages[0]


def test_legacy_commands_still_exist():
    # Deprecated, not removed: scripts pinned to them keep working across the
    # upgrade. Checked through the registry because `db data --help` needs a
    # resolved config and this assertion is about registration, not context.
    registry = framework_app.registry

    assert registry.get_command(("db", "data", "backup")) is not None
    assert registry.get_command(("db", "data", "restore")) is not None


@pytest.mark.parametrize("command", ["db_backup", "db_restore"])
def test_legacy_docstrings_name_the_replacement(command):
    from daylily_tapdb.cli import db as db_mod

    doc = getattr(db_mod, command).__doc__ or ""

    assert "DEPRECATED" in doc
    assert "tapdb backup" in doc


def test_legacy_behaviour_is_unchanged_apart_from_the_notice():
    """Deprecation must not alter what the old commands do.

    The only edit to each was an added warning call; the five-table list and
    the psql restore are untouched, so a pinned script behaves identically.
    """
    import inspect

    from daylily_tapdb.cli import db as db_mod

    source = inspect.getsource(db_mod.db_backup)

    assert "_warn_legacy_backup_command" in source
    # The legacy shortcomings are still present -- that is the point of
    # deprecating rather than silently "fixing" a command scripts depend on.
    assert "generic_template" in source
    assert "pg_dump" in source


def test_json_payloads_are_serialisable():
    # Everything a command emits must survive json.dumps; a dataclass leaking
    # into a payload would break --json for automation only, not for humans.
    from daylily_tapdb.backup.service import BackupListing

    payload = BackupListing().to_payload()

    assert json.loads(json.dumps(payload)) == payload
