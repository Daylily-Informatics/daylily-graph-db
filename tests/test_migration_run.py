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


@pytest.mark.parametrize(
    "invalid",
    [
        "attempt",
        "target",
        "unbound",
        "retryable",
        "other-database",
        "non-object",
        "missing-native-result",
        "missing-attempt",
        None,
    ],
)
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
    record = {"migration_attempt": binding, "result": native}
    if invalid == "unbound":
        record = native
    elif invalid == "non-object":
        record = []
    elif invalid == "missing-native-result":
        del record["result"]
    elif invalid == "missing-attempt":
        del result["attempt"]
    elif invalid == "other-database":
        kwargs["target"] = dict(plan["target"], database="other")
    evidence.write_text(json.dumps(record))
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


@pytest.fixture
def prepared_definition(tmp_path, attributed_write):
    import sys

    from tests.test_cli_registry import _write_config

    config = _write_config(tmp_path / "tapdb.yaml")
    attribution = tmp_path / "operator.json"
    attribution.write_text(attributed_write.to_json())
    aws_config = tmp_path / "aws-config"
    aws_config.write_text("[profile unused]\n")
    return {
        "run_id": "preserved",
        "mode": "preserved",
        "stop_after": "runtime_bind",
        "execution_backend": "local",
        "operator_argv": [sys.executable, "-m", "daylily_tapdb"],
        "working_directory": str(tmp_path),
        "log_directory": str(tmp_path),
        "aws_profile": "unused",
        "aws_config_file": str(aws_config),
        "attribution": str(attribution),
        "stages": [
            {"kind": "quiesce", "commands": [{"argv": [sys.executable]}]},
            *[
                {"kind": kind, "commands": [{"argv": argv, "config": str(config)}]}
                for kind, argv in (
                    ("backup", ["backup", "create"]),
                    ("schema_migrate", ["db", "schema", "migrate", "--apply"]),
                    ("runtime_bind", ["db", "runtime-principal", "bind", "--apply"]),
                )
            ],
        ],
    }


def test_preserved_run_resumes_only_the_failed_stage(
    prepared_definition, tmp_path, monkeypatch
):
    target = {"database": "control", "schema_name": "orchestration"}
    plan = migration.prepare_run(prepared_definition, target=target)
    launches = []
    receipts_dir = tmp_path / "receipts"
    receipts_dir.mkdir()

    def launch(argv, **options):
        binding = json.loads(options["env"]["TAPDB_MIGRATION_ATTEMPT"])
        stage, attempt = binding["stage"], binding["attempt"]
        launches.append((stage, attempt))
        if stage != "quiesce":
            assert binding["target"]["database"] == "tapdb_shared"
            assert (
                argv[argv.index("--config") + 1] == binding["target"]["config_identity"]
            )
            assert (
                argv[argv.index("--attribution") + 1]
                == prepared_definition["attribution"]
            )
        options["stdout"].write(json.dumps(binding).encode())
        code = 2 if stage == "runtime_bind" and attempt == 1 else 0
        return SimpleNamespace(stderr=BytesIO(b"progress\n"), wait=lambda: code)

    monkeypatch.setattr(migration.subprocess, "Popen", launch)
    first = migration.run_migration(plan, target=target, receipts_dir=receipts_dir)
    assert first["phase"] == "failed" and first["returncode"] == 2
    result = migration.run_migration(plan, target=target, receipts_dir=receipts_dir)
    assert result["stopped_after"] == "runtime_bind"
    assert launches == [
        ("quiesce", 1),
        ("backup", 1),
        ("schema_migrate", 1),
        ("runtime_bind", 1),
        ("runtime_bind", 2),
    ]
    assert json.loads((tmp_path / "preserved_003.stdout").read_text())["attempt"] == 2


def test_native_command_refuses_a_changed_database_before_launch(
    prepared_definition, tmp_path, monkeypatch
):
    config = tmp_path / "tapdb.yaml"
    target = {"database": "control", "schema_name": "orchestration"}
    plan = migration.prepare_run(prepared_definition, target=target)
    config.write_text(
        config.read_text().replace("database: tapdb_shared", "database: alternate")
    )
    launches = []

    def start(argv, **options):
        launches.append(argv)
        return SimpleNamespace(stderr=BytesIO(), wait=lambda: 0)

    monkeypatch.setattr(migration.subprocess, "Popen", start)
    with pytest.raises(ValueError, match="target differs"):
        migration.run_migration(plan, target=target, receipts_dir=tmp_path)
    assert launches == [prepared_definition["stages"][0]["commands"][0]["argv"]]


@pytest.mark.parametrize(
    "change",
    [
        "config",
        "attribution",
        "wrong_command",
        "missing_apply",
        "missing_stage",
        "order",
        "fresh",
    ],
)
def test_preparation_requires_a_bound_native_lifecycle(prepared_definition, change):
    stages = prepared_definition["stages"]
    migrate = stages[2]["commands"][0]["argv"]
    if change in ("config", "attribution"):
        migrate.append("--" + change + "=/alternate")
    elif change == "wrong_command":
        migrate[2] = "apply"
    elif change == "missing_apply":
        migrate.pop()
    elif change == "missing_stage":
        del stages[1]
    elif change == "order":
        stages[1], stages[2] = stages[2], stages[1]
    else:
        prepared_definition["mode"] = "fresh"
    with pytest.raises(ValueError):
        migration.prepare_run(prepared_definition, target={})


def test_cli_signal_requires_an_explicit_native_decision_before_retry(
    prepared_definition, monkeypatch, tmp_path
):
    from typer.testing import CliRunner

    from daylily_tapdb.cli import framework_app

    runner = CliRunner()
    config = prepared_definition["stages"][1]["commands"][0]["config"]
    definition = tmp_path / "definition.json"
    definition.write_text(json.dumps(prepared_definition))
    plan_path = tmp_path / "plan.json"
    directory = tmp_path / "receipts"
    directory.mkdir()
    paths = ["--plan", plan_path, "--receipts-dir", directory]
    attempts = []

    def invoke(*args, expected=0, dry_run=False):
        options = ["--config", config, "--json"]
        if dry_run:
            options.append("--dry-run")
        response = runner.invoke(
            framework_app,
            [*options, "db", "migration-run", *map(str, args)],
        )
        assert response.exit_code == expected, response.output + repr(
            response.exception
        )
        if expected != 2:
            return json.loads(response.stdout)

    def launch(argv, **options):
        binding = json.loads(options["env"]["TAPDB_MIGRATION_ATTEMPT"])
        attempts.append((binding["stage"], binding["attempt"]))
        return SimpleNamespace(
            stderr=BytesIO(), wait=lambda: -15 if len(attempts) == 1 else 0
        )

    monkeypatch.setattr(migration.subprocess, "Popen", launch)
    prepare = ["prepare", "--definition", definition, "--receipt", plan_path]
    prepared = invoke(*prepare)
    invoke(*prepare, expected=2)  # The immutable plan cannot be overwritten.
    preview = invoke("resume", *paths, dry_run=True)
    assert preview["dry_run"] is True and attempts == []
    plan = preview["plan"]
    assert plan["sha256"] == prepared["sha256"]
    state = invoke("resume", *paths, expected=-15)
    assert state["phase"] == "unknown"
    invoke("resume", *paths, expected=2)
    assert attempts == [("quiesce", 1)]

    native = tmp_path / "owning-command.json"
    native.write_text(
        json.dumps(
            {
                "migration_attempt": migration._attempt_binding(state),
                "result": {"disposition": "retryable"},
            }
        )
    )
    result = tmp_path / "reconcile.json"
    reconcile = ["reconcile", *paths, "--result", result]
    invoke(*reconcile, expected=2)
    result.write_text(
        json.dumps(
            {
                "plan_sha256": plan["sha256"],
                "command_index": 0,
                "attempt": 1,
                "target": plan["target"],
                "disposition": "retryable",
                "native_receipt": str(native),
            }
        )
    )
    assert invoke(*reconcile)["phase"] == "failed"
    assert invoke("resume", *paths)["phase"] == "succeeded"
    assert attempts == [
        ("quiesce", 1),
        ("quiesce", 2),
        ("backup", 1),
        ("schema_migrate", 1),
        ("runtime_bind", 1),
    ]


@pytest.mark.parametrize(
    ("stage", "outcome"),
    [
        ("backup", {"dry_run": False, "receipt_id": "fixture-backup"}),
        ("schema_migrate", {"recovery_completion": {"status": "committed"}}),
        ("runtime_bind", {"operation": "bind", "status": "applied"}),
        ("archive", {"phase": "acquired"}),
        (
            "allocator_advance",
            seal_receipt(
                {"schema_version": "tapdb-sequence-apply/v1", "phase": "committed"}
            ),
        ),
    ],
)
def test_bound_native_stdout_uses_its_stage_specific_completion(
    run, tmp_path, stage, outcome
):
    plan, kwargs = run
    plan["definition"]["stages"][0]["kind"] = stage
    plan = seal_receipt(plan)
    output = tmp_path / "resume_000_001.stdout"
    output.write_text(json.dumps(outcome))
    write_receipt(
        kwargs["receipts_dir"],
        operation=migration.OPERATION,
        status="intent",
        actor=Actor(surface="cli", username=plan["actor"]),
        detail=dict(
            plan_sha256=plan["sha256"],
            run_id="resume",
            command_index=0,
            attempt=1,
            target=plan["target"],
            stage=stage,
            phase="running",
            stdout=str(output),
        ),
    )
    result = tmp_path / "reconciled.json"
    result.write_text(
        json.dumps(
            dict(
                plan_sha256=plan["sha256"],
                command_index=0,
                attempt=1,
                target=plan["target"],
                disposition="succeeded",
                native_receipt=str(output),
            )
        )
    )
    status = migration.reconcile_run(plan, result_path=result, **kwargs)
    assert status["phase"] == "succeeded"
    assert json.loads((tmp_path / "resume_000.stdout").read_text()) == outcome
    with pytest.raises(ValueError, match="uncertain command"):
        migration.reconcile_run(plan, result_path=result, **kwargs)


def test_publication_never_overwrites_another_attempt(run, monkeypatch, tmp_path):
    plan, kwargs = run
    alias = tmp_path / "resume_000.stdout"
    alias.write_text("another run")
    launches = []

    def launch(argv, **options):
        launches.append(argv)
        return SimpleNamespace(stderr=BytesIO(), wait=lambda: 0)

    monkeypatch.setattr(migration.subprocess, "Popen", launch)
    with pytest.raises(ValueError, match="different attempt"):
        migration.run_migration(plan, **kwargs)
    assert alias.read_text() == "another run"
    with pytest.raises(ValueError, match="different prepared plan"):
        migration.run_migration(seal_receipt(dict(plan, actor="different")), **kwargs)
    assert len(launches) == 1


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("working_directory", "relative", "absolute"),
        ("attribution", "/no-such-operator-identity.json", "missing"),
        ("operator_argv", [], "executable"),
        ("run_id", "../another", "run_id"),
        ("mode", "implicit", "mode"),
        ("stop_after", "restart", "stop_after"),
        ("stop_after", "activate", "last stage"),
        ("aws_profile", "", "aws_profile"),
        ("stages", [], "ordered list"),
        ("stages", [{"kind": "backup", "commands": []}], "explicit commands"),
        (
            "stages",
            [{"kind": "backup", "commands": [{"argv": ["backup", "create"]}]}],
            "requires exactly",
        ),
        (
            "stages",
            [{"kind": "quiesce", "commands": [{"argv": "service stop"}]}],
            "array",
        ),
    ],
)
def test_preparation_refuses_ambiguous_operator_inputs(
    prepared_definition, field, value, reason
):
    prepared_definition[field] = value
    with pytest.raises(ValueError, match=reason):
        migration.prepare_run(prepared_definition, target={})


def test_fresh_plan_distinguishes_the_fenced_source_and_replacement(
    prepared_definition, tmp_path
):
    import sys

    stages = prepared_definition["stages"]
    source = stages[1]["commands"][0]["config"]
    destination = tmp_path / "replacement.yaml"
    destination.write_text(
        (tmp_path / "tapdb.yaml")
        .read_text()
        .replace("database: tapdb_shared", "database: replacement")
    )
    destination.chmod(0o600)
    stages[2:] = [
        {
            "kind": kind,
            "commands": [
                {
                    "config": source if kind == "archive" else str(destination),
                    "argv": command.split(),
                }
            ],
        }
        for kind, command in (
            ("archive", "db archive fence --apply"),
            ("create_target", "db create"),
            ("schema_apply", "db schema apply"),
            ("allocator_advance", "db sequences advance --apply"),
            ("templates", "db data seed"),
            ("runtime_bind", "db runtime-principal bind --apply"),
        )
    ]
    prepared_definition.update(mode="fresh", stop_after="activate")
    stages.extend(
        [
            {
                "kind": "app_bootstrap",
                "commands": [
                    {
                        "argv": [
                            sys.executable,
                            "--attribution",
                            prepared_definition["attribution"],
                        ]
                    }
                ],
            },
            {"kind": "activate", "commands": [{"argv": [sys.executable]}]},
        ]
    )
    scope = {"database": "replacement"}
    plan = migration.prepare_run(prepared_definition, target=scope)
    assert [item["database"] for item in plan["command_targets"]] == [
        "replacement",
        "tapdb_shared",
        "tapdb_shared",
        *(["replacement"] * 7),
    ]
    stages[-2]["commands"][0]["argv"].pop()
    with pytest.raises(ValueError, match="forward --attribution"):
        migration.prepare_run(prepared_definition, target=scope)
    stages[2]["commands"][0]["argv"].pop()
    with pytest.raises(ValueError, match="archive fence"):
        migration.prepare_run(prepared_definition, target=scope)


def test_prelaunch_failure_is_distinct_from_an_interrupted_command(run, monkeypatch):
    plan, kwargs = run

    def absent(*args, **kwargs):
        raise FileNotFoundError("missing executable")

    monkeypatch.setattr(migration.subprocess, "Popen", absent)
    with pytest.raises(FileNotFoundError):
        migration.run_migration(plan, **kwargs)
    state = migration._history(kwargs["receipts_dir"], plan)[0]
    assert state["phase"] == "failed" and state["launch_error"] == "FileNotFoundError"
