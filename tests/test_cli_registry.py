from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from cli_core_yo.app import run
from click import unstyle
from typer.testing import CliRunner

from daylily_tapdb.cli import framework_app, spec
from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.runtime_info import build_runtime_info

runner = CliRunner()


def _write_config(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    domain_registry = path.parent / "domain_code_registry.json"
    prefix_registry = path.parent / "prefix_ownership_registry.json"
    domain_registry.write_text(
        '{"version":"0.4.0","domains":{"Z":{"name":"test-localhost"}}}\n',
        encoding="utf-8",
    )
    prefix_registry.write_text(
        (
            '{"version":"0.4.0","ownership":{"Z":{"TPX":{"issuer_app_code":"daylily-tapdb"},'
            '"EDG":{"issuer_app_code":"daylily-tapdb"},'
            '"ADT":{"issuer_app_code":"daylily-tapdb"},'
            '"SYS":{"issuer_app_code":"daylily-tapdb"},'
            '"MSG":{"issuer_app_code":"daylily-tapdb"}}}}\n'
        ),
        encoding="utf-8",
    )
    path.write_text(
        "meta:\n"
        "  config_version: 4\n"
        "  issuance_profile: {version: 1, mode: canonical}\n"
        "  client_id: alpha\n"
        "  database_name: beta\n"
        "  owner_repo_name: daylily-tapdb\n"
        f"  domain_registry_path: {domain_registry}\n"
        f"  prefix_ownership_registry_path: {prefix_registry}\n"
        "admin:\n"
        "  footer:\n"
        "    repo_url: https://example.com/tapdb\n"
        "  session:\n"
        "    secret: secret123\n"
        "  auth:\n"
        "    mode: tapdb\n"
        "    disabled_user:\n"
        "      email: tapdb-admin@localhost\n"
        "      role: admin\n"
        "    shared_host:\n"
        "      session_secret: shared-secret\n"
        "      session_cookie: session\n"
        "      session_max_age_seconds: 1209600\n"
        "  cors:\n"
        "    allowed_origins: []\n"
        "  ui:\n"
        "    tls:\n"
        "      cert_path: ''\n"
        "      key_path: ''\n"
        "  metrics:\n"
        "    enabled: true\n"
        "    queue_max: 20000\n"
        "    flush_seconds: 1.0\n"
        "  db_pool_size: 5\n"
        "  db_max_overflow: 10\n"
        "  db_pool_timeout: 30\n"
        "  db_pool_recycle: 1800\n"
        "target:\n"
        "  engine_type: local\n"
        "  host: localhost\n"
        "  port: '5533'\n"
        "  ui_port: '8911'\n"
        "  domain_code: Z\n"
        "  user: tapdb\n"
        "  password: ''\n"
        "  database: tapdb_shared\n"
        "  schema_name: tapdb_beta\n"
        "safety:\n"
        "  safety_tier: shared\n"
        "  destructive_operations: confirm_required\n",
        encoding="utf-8",
    )
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    return path


def test_canonical_example_is_v4_runtime_parseable(tmp_path: Path) -> None:
    repository_root = Path(__file__).resolve().parents[1]
    example = repository_root / "config" / "tapdb-config-example.yaml"
    domain_registry = tmp_path / "domain_code_registry.json"
    prefix_registry = tmp_path / "prefix_ownership_registry.json"
    domain_registry.write_text(
        '{"version":"0.4.0","domains":{"Z":{"name":"test-localhost"}}}\n',
        encoding="utf-8",
    )
    prefix_registry.write_text(
        '{"version":"0.4.0","ownership":{"Z":{"TPX":'
        '{"issuer_app_code":"daylily-tapdb"}}}}\n',
        encoding="utf-8",
    )
    config_path = tmp_path / "tapdb-config.yaml"
    config_text = example.read_text(encoding="utf-8").replace(
        "~/.config/tapdb/domain_code_registry.json", str(domain_registry)
    )
    config_text = config_text.replace(
        "~/.config/tapdb/prefix_ownership_registry.json", str(prefix_registry)
    )
    config_path.write_text(config_text, encoding="utf-8")
    config_path.chmod(stat.S_IRUSR | stat.S_IWUSR)

    cfg = get_db_config(config_path=config_path)
    payload = build_runtime_info(
        config_path=config_path,
        probe_database=False,
        resolved_config=cfg,
    )

    assert cfg["target_name"] == "target"
    assert cfg["engine_type"] == "local"
    assert cfg["schema_name"] == "tapdb_local"
    assert payload["format"] == "tapdb.runtime-info/v1"
    assert payload["config"]["path"] == str(config_path)
    assert "replace-me" not in json.dumps(payload, sort_keys=True)


def test_cli_spec_declares_immutable_invocation_options() -> None:
    assert framework_app.spec is spec
    assert spec.context is not None
    assert [option.name for option in spec.context.options] == [
        "attribution",
        "client_id",
        "database_name",
    ]


def test_cli_registry_exposes_command_tree_and_policies() -> None:
    assert framework_app is not None
    registry = framework_app.registry

    for argv in (
        ["version"],
        ["info"],
        ["config", "path"],
        ["db-config", "init"],
        ["ui", "status"],
        ["validation", "assess"],
        ["repair", "create"],
        ["db", "schema", "drift-check"],
        ["pg", "status"],
        ["users", "delete"],
        ["cognito", "status"],
        ["aurora", "status"],
    ):
        assert registry.get_command(tuple(argv)) is not None

    version_cmd = registry.get_command(("version",))
    info_cmd = registry.get_command(("info",))
    db_config_init_cmd = registry.get_command(("db-config", "init"))
    ui_start_cmd = registry.get_command(("ui", "start"))
    validation_assess_cmd = registry.get_command(("validation", "assess"))
    repair_create_cmd = registry.get_command(("repair", "create"))
    user_delete_cmd = registry.get_command(("users", "delete"))

    assert version_cmd is not None
    assert version_cmd.policy.runtime_guard == "exempt"

    assert info_cmd is not None
    assert info_cmd.policy.runtime_guard == "exempt"
    assert info_cmd.policy.supports_json is True

    assert db_config_init_cmd is not None
    assert db_config_init_cmd.policy.mutates_state is True

    assert ui_start_cmd is not None
    assert ui_start_cmd.policy.long_running is True

    assert validation_assess_cmd is not None
    assert validation_assess_cmd.policy.supports_json is True
    assert validation_assess_cmd.policy.mutates_state is False

    assert repair_create_cmd is not None
    assert repair_create_cmd.policy.supports_json is True
    assert repair_create_cmd.policy.mutates_state is True

    assert user_delete_cmd is not None
    assert user_delete_cmd.policy.interactive is True


def test_root_json_is_global_for_version() -> None:
    assert framework_app is not None

    result = runner.invoke(framework_app, ["--json", "version"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["app"] == "TapDB CLI"


@pytest.mark.parametrize("valid, expected_status", [(True, 0), (False, 1)])
def test_framework_xrf_audit_emits_json_and_preserves_status(
    tmp_path, monkeypatch, capsys, valid, expected_status
):
    from daylily_tapdb import external_reference_audit
    from daylily_tapdb.cli import validation

    config = _write_config(tmp_path / "tapdb-config.yaml")
    session = object()

    class Connection:
        @contextmanager
        def session_scope(self, *, commit):
            assert commit is False
            yield session

    @contextmanager
    def get_db(config_path):
        assert config_path == str(config)
        yield Connection()

    def audit(active_session, *, sample_limit):
        assert active_session is session and sample_limit == 7
        return {"ok": valid, "violations": 0 if valid else 1}

    monkeypatch.setattr(validation, "get_db", get_db)
    monkeypatch.setattr(external_reference_audit, "audit_external_references", audit)
    # CliRunner defaults to standalone mode. Exercise the actual installed
    # command runner, whose exit handling is different.
    status = run(
        spec,
        [
            "--config",
            str(config),
            "--json",
            "validation",
            "external-references",
            "--sample-limit",
            "7",
        ],
    )
    assert status == expected_status
    assert json.loads(capsys.readouterr().out) == {
        "ok": valid,
        "violations": 0 if valid else 1,
    }


def test_framework_reports_unavailable_user_store(tmp_path, monkeypatch, capsys):
    from daylily_tapdb.cli import user

    config = _write_config(tmp_path / "tapdb-config.yaml")

    def unavailable(*args, **kwargs):
        raise RuntimeError("user store offline")

    monkeypatch.setattr(user, "_open_connection", unavailable)
    status = run(spec, ["--config", str(config), "users", "list"])
    assert status == 1
    assert "user store offline" in capsys.readouterr().err


def test_integrity_cli_requires_a_separate_reviewed_apply(
    tmp_path, monkeypatch, capsys
):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock

    from daylily_tapdb import integrity_lifecycle, runtime_principal
    from daylily_tapdb.cli import db_config

    config = tmp_path / "target.yaml"
    control = tmp_path / "control.yaml"
    for path in (config, control):
        path.write_text("target: {}\n")
    target_cfg = {"database": "target"}
    control_cfg = {"database": "control"}

    def get_config(*, config_path=None):
        if config_path is None:
            return target_cfg
        assert config_path == str(control)
        return control_cfg

    monkeypatch.setattr(db_config, "get_db_config", get_config)
    connection = SimpleNamespace(begin=nullcontext)
    operator = Mock(return_value=nullcontext(connection))
    monkeypatch.setattr(runtime_principal, "operator_session", operator)
    plan = {"sha256": "reviewed-digest", "operations": ["adopt"]}
    planner = Mock(return_value=plan)
    apply = Mock(return_value={"status": "committed"})
    monkeypatch.setattr(integrity_lifecycle, "plan_adoption", planner)
    monkeypatch.setattr(integrity_lifecycle, "adopt_integrity", apply)
    output, receipt = tmp_path / "plan.json", tmp_path / "result.json"
    family, provider = tmp_path / "family.json", tmp_path / "provider.json"
    family.write_text('{"family": "reviewed"}')
    provider.write_text('{"provider": "local"}')
    root = ["--config", str(config), "--json", "integrity-adopt"]
    journals = ["--receipts-dir", str(tmp_path)]
    prepare = [
        *root,
        "plan",
        *journals,
        "--output",
        str(output),
        "--recovery-family",
        str(family),
    ]
    assert run(spec, prepare) == 0
    assert json.loads(capsys.readouterr().out) == {
        "plan": str(output),
        "sha256": plan["sha256"],
    }
    operator.assert_called_once_with(target_cfg, isolation_level="REPEATABLE READ")
    planner.assert_called_once_with(
        connection,
        target_cfg,
        receipts_dir=tmp_path,
        recovery_family={"family": "reviewed"},
    )
    execute = [
        *root,
        "apply",
        *journals,
        "--plan",
        str(output),
        "--control-config",
        str(control),
        "--receipt",
        str(receipt),
        "--provider-contract",
        str(provider),
    ]
    assert run(spec, execute) != 0
    assert "explicit --apply" in unstyle(capsys.readouterr().err)
    apply.assert_not_called()
    assert run(spec, [*execute, "--apply"]) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "committed"}
    apply.assert_called_once_with(
        target_cfg,
        control_cfg,
        plan=plan,
        receipts_dir=tmp_path,
        provider_contract={"provider": "local"},
    )


@pytest.mark.parametrize(
    ("options", "required"),
    [([], "--apply"), (["--apply"], "--attribution")],
)
def test_reference_write_requires_explicit_apply_and_actor(
    tmp_path, capsys, options, required
):
    config = _write_config(tmp_path / "tapdb-config.yaml")
    assert run(spec, ["--config", str(config), "references", "register", *options]) != 0
    result = capsys.readouterr()
    assert not result.out
    assert required in unstyle(result.err)


def test_identity_cli_keeps_limit_diagnostics_out_of_receipts(
    tmp_path, monkeypatch, capsys
):
    from contextlib import nullcontext
    from unittest.mock import Mock

    from daylily_tapdb import identity_prefix_inventory
    from daylily_tapdb.cli import identity
    from daylily_tapdb.identity_inventory import InventoryLimitExceededError

    cfg = _write_config(tmp_path / "tapdb-config.yaml")
    receipt = tmp_path / "inventory.json"
    command = ["--config", str(cfg), "--json", "db", "identity", "inventory"]
    operator = Mock(return_value=nullcontext(object()))
    monkeypatch.setattr(identity, "operator_connection", operator)
    error = InventoryLimitExceededError(
        table="audit_log",
        processed_rows=2,
        accumulated_bytes=1020,
        attempted_bytes=1300,
        limit_name="max_receipt_bytes",
        configured_value=1024,
        attempted_value=1300,
    )
    full = Mock(side_effect=error)
    monkeypatch.setattr(identity, "capture_identity_inventory", full)
    assert run(spec, [*command, "--receipt-only"]) == 2
    assert "--receipt" in json.loads(capsys.readouterr().err)["error"]["message"]
    operator.assert_not_called()

    assert run(spec, [*command, "--receipt", str(receipt)]) == 2
    result = capsys.readouterr()
    assert not result.out and not receipt.exists()
    problem = json.loads(result.err)["error"]
    assert problem["code"] == "identity_inventory_limit"
    assert problem["details"] == error.diagnostics

    # Discovery remains a separate, explicitly selected operation after refusal.
    prefix = Mock(return_value={"has_database_use": False})
    monkeypatch.setattr(identity_prefix_inventory, "capture_prefix_usage", prefix)
    assert run(spec, [*command, "--prefix", "LX"]) == 0
    assert json.loads(capsys.readouterr().out) == {"has_database_use": False}
    assert prefix.call_args.kwargs["prefix"] == "LX"
    full.assert_called_once()


def test_framework_info_is_shared_runtime_payload_with_local_or_global_json(
    tmp_path: Path,
) -> None:
    assert framework_app is not None
    cfg_path = _write_config(tmp_path / "tapdb-config.yaml")

    local = runner.invoke(
        framework_app,
        ["--config", str(cfg_path), "info", "--json"],
    )
    global_flag = runner.invoke(
        framework_app,
        ["--config", str(cfg_path), "--json", "info"],
    )

    assert local.exit_code == 0, local.output
    assert global_flag.exit_code == 0, global_flag.output
    local_payload = json.loads(local.stdout)
    assert json.loads(global_flag.stdout) == local_payload
    assert local_payload["format"] == "tapdb.runtime-info/v1"
    assert local_payload["config"]["path"] == str(cfg_path)
    assert local_payload["scope"]["client_id"] == "alpha"
    rendered = json.dumps(local_payload, sort_keys=True)
    assert "secret123" not in rendered
    assert "shared-secret" not in rendered


def test_framework_info_help_describes_the_tapdb_command() -> None:
    assert framework_app is not None

    result = runner.invoke(framework_app, ["info", "--help"])
    help_text = unstyle(result.output)

    assert result.exit_code == 0, result.output
    assert "shared sanitized runtime-information payload" in help_text
    assert "--json" in help_text
    registry_info = framework_app.registry.get_command(("info",))
    assert registry_info is not None
    assert registry_info.callback.__module__ == "daylily_tapdb.cli"


def test_module_entrypoint_uses_shared_runtime_info_command(tmp_path: Path) -> None:
    cfg_path = _write_config(tmp_path / "tapdb-config.yaml")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "daylily_tapdb.cli",
            "--config",
            str(cfg_path),
            "info",
            "--json",
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["format"] == "tapdb.runtime-info/v1"
    assert payload["config"]["path"] == str(cfg_path)


def test_json_rejected_for_non_json_command(tmp_path: Path) -> None:
    assert framework_app is not None
    from tests.test_cli_service_readiness import _aurora_config_args

    # Supply all required arguments to reach the registered policy. Missing
    # inputs are a separate parser error before CLI Core dispatches a command.
    cfg_path, args = _aurora_config_args(tmp_path)
    result = runner.invoke(framework_app, ["--json", *args])
    assert not cfg_path.exists()
    assert result.exit_code == 2
    assert not result.stdout
    payload = json.loads(result.stderr)
    assert payload["error"]["code"] == "contract_violation"
    assert payload["error"]["details"]["command"] == "db-config init"


def test_framework_invocation_context_reaches_runtime_command(tmp_path: Path) -> None:
    assert framework_app is not None
    cfg_path = _write_config(tmp_path / "tapdb-config.yaml")

    result = runner.invoke(
        framework_app,
        ["--config", str(cfg_path), "ui", "status"],
    )

    assert result.exit_code == 0
    assert "not running" in result.stdout.lower()


def test_read_only_command_rejects_dry_run_before_dispatch():
    result = runner.invoke(framework_app, ["--json", "--dry-run", "info"])
    assert result.exit_code == 2
    assert not result.stdout
    assert json.loads(result.stderr)["error"]["details"]["command"] == "info"


def test_registry_exposes_only_supported_preview_handlers():
    from daylily_tapdb.cli._command_policy import DRY_RUN_COMMANDS

    registered = {
        ("/".join(entry.path[:-1]), entry.name)
        for entry in framework_app.registry.command_registrations()
        if entry.supports_dry_run and entry.path[0] != "config"
    }
    assert registered == DRY_RUN_COMMANDS


@pytest.mark.parametrize("machine", [False, True])
def test_cli_output_has_one_document_and_rejects_opaque_values(capsys, machine):
    from datetime import date
    from decimal import Decimal
    from types import SimpleNamespace

    from cli_core_yo.runtime import invocation_context

    from daylily_tapdb.cli.output import emit_document

    with invocation_context(SimpleNamespace(json_mode=machine)):
        emit_document({"day": date(2026, 12, 13), "count": Decimal("4.20")})
        assert json.loads(capsys.readouterr().out) == {
            "day": "2026-12-13",
            "count": "4.20",
        }
        with pytest.raises(TypeError, match="Unsupported result type"):
            emit_document({"private": object()})
        assert not capsys.readouterr().out


def test_dispatched_namespace_cannot_supply_a_missing_target(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from cli_core_yo import runtime

    from daylily_tapdb.cli import context
    from daylily_tapdb.cli.db_config import get_config_path

    parent = _write_config(tmp_path / "parent" / "config.yaml")
    monkeypatch.setattr(context, "_ACTIVE_CONFIG_PATH", parent)
    child = runtime.service_settings(spec)
    with runtime.invocation_context(
        SimpleNamespace(
            spec=spec,
            settings=child,
            invocation={"client_id": "alpha", "database_name": "beta"},
        )
    ):
        with pytest.raises(RuntimeError, match="--config"):
            get_config_path()
        with pytest.raises(RuntimeError, match="--config"):
            context.resolve_context()
    assert context.active_config_path() == parent
