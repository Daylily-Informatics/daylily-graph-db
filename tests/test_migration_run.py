"""Migration receipts bind an interrupted command to its target and launch."""

from __future__ import annotations

import json
from io import BytesIO
from types import SimpleNamespace

import pytest

from daylily_tapdb import migration_run as migration
from daylily_tapdb.backup.receipts import Actor, write_receipt
from daylily_tapdb.identity_inventory import seal_receipt


@pytest.fixture
def run(tmp_path):
    target = {"database": "disposable", "schema_name": "source"}
    plan = seal_receipt(
        {
            "schema_version": migration.VERSION,
            "tapdb_version": migration.version("daylily-tapdb"),
            "target": target,
            "command_targets": [target],
            "actor": "operator",
            "definition": {
                "run_id": "resume",
                "working_directory": str(tmp_path),
                "log_directory": str(tmp_path),
                "stages": [{"kind": "quiesce", "commands": [{"argv": ["service"]}]}],
                "stop_after": "quiesce",
                "aws_profile": "unused",
                "aws_config_file": str(tmp_path / "unused"),
            },
        }
    )
    directory = tmp_path / "receipts"
    directory.mkdir()
    return plan, {"target": target, "receipts_dir": directory}


def test_completed_command_resumes_publication_without_relaunch(
    run, monkeypatch, tmp_path
):
    plan, kwargs = run
    launches = []

    def launch(argv, **options):
        launches.append(json.loads(options["env"]["TAPDB_MIGRATION_ATTEMPT"]))
        options["stdout"].write(b"successful output")
        return SimpleNamespace(stderr=BytesIO(), wait=lambda: 0)

    def interrupted(detail):
        raise OSError("interrupted publication")

    monkeypatch.setattr(migration.subprocess, "Popen", launch)
    with monkeypatch.context() as failed:
        failed.setattr(migration, "_publish_result", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            migration.run_migration(plan, **kwargs)
    assert migration.run_migration(plan, **kwargs)["phase"] == "succeeded"
    assert (tmp_path / "resume_000.stdout").read_bytes() == b"successful output"
    assert len(launches) == 1
    assert launches[0]["target"] == plan["target"]
    assert launches[0]["attempt"] == 1


@pytest.mark.parametrize("invalid", ["attempt", "target", "unbound", "retryable", None])
def test_uncertain_reconciliation_requires_the_owning_attempt(run, tmp_path, invalid):
    plan, kwargs = run
    stdout = tmp_path / "resume_000_002.stdout"
    stdout.write_text("recorded output")
    detail = dict(
        plan_sha256=plan["sha256"],
        run_id="resume",
        command_index=0,
        attempt=2,
        target=plan["target"],
        stage="quiesce",
        phase="running",
        stdout=str(stdout),
    )
    write_receipt(
        kwargs["receipts_dir"],
        operation=migration.OPERATION,
        status="intent",
        actor=Actor(surface="cli", username="operator"),
        detail=detail,
    )
    with pytest.raises(ValueError, match="unknown outcome"):
        migration.run_migration(plan, **kwargs)
    evidence = tmp_path / "native"
    binding = migration._attempt_binding(detail)
    native = {"returncode": 0}
    result = dict(
        plan_sha256=plan["sha256"],
        command_index=0,
        attempt=2,
        target=plan["target"],
        disposition="succeeded",
        native_receipt=str(evidence),
    )
    if invalid == "attempt":
        result["attempt"] = 1
    if invalid == "target":
        native["target"] = dict(plan["target"], database="other")
    if invalid == "retryable":
        result["disposition"] = "retryable"
    evidence.write_text(
        json.dumps(
            native
            if invalid == "unbound"
            else {"migration_attempt": binding, "result": native}
        )
    )
    result_path = tmp_path / "result"
    result_path.write_text(json.dumps(result))
    if invalid:
        with pytest.raises(ValueError):
            migration.reconcile_run(plan, result_path=result_path, **kwargs)
    else:
        assert (
            migration.reconcile_run(plan, result_path=result_path, **kwargs)["phase"]
            == "succeeded"
        )
