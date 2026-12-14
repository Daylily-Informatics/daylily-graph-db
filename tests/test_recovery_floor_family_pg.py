"""Fresh-process recovery across two different physical replacement databases."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from uuid import uuid4

import pytest

from daylily_tapdb.backup import service, verify
from daylily_tapdb.backup.receipts import read_receipts
from daylily_tapdb.backup.recovery import build_recovery_family, recovery_family_state
from daylily_tapdb.backup.source_contract import capture_source_contract
from daylily_tapdb.runtime_principal import operator_session
from daylily_tapdb.sequences import (
    apply_writer_fence_takeover,
    build_writer_fence_takeover_plan,
    sequence_next_value,
)
from tests.test_recovery_floor_pg import historical_source as source_fixture


@pytest.fixture(name="historical_source")
def source(pg_instance, tmp_path):
    yield from source_fixture.__wrapped__(pg_instance, tmp_path)


CHILD = """
import json, os, sys
from pathlib import Path
from sqlalchemy import text
from daylily_tapdb.backup import service
from daylily_tapdb.backup.receipts import Actor
from daylily_tapdb.backup.recovery import begin_recovery, observe_recovery
from daylily_tapdb.runtime_principal import operator_session
from daylily_tapdb.sequences import acquire_database_writer_fence, capture_sequence_inventory
p = json.load(sys.stdin)
cfg, family = p['cfg'], p['family']
directory = Path(p['directory'])
with operator_session(p['control'], isolation_level='REPEATABLE READ') as control, operator_session(cfg, isolation_level='REPEATABLE READ') as connection:
    with connection.begin():
        inventory = capture_sequence_inventory(connection, schema_name=cfg['schema_name'], target=service.inventory_target(cfg))
    acquire_database_writer_fence(connection, control_connection=control, inventory=inventory, receipts_dir=directory, recovery_family=family)
    transaction = connection.begin()
    actor = Actor(surface='cli', username=cfg['operator_user'])
    intent = begin_recovery(directory, target=inventory['target'], inventories=[inventory], evidence={'purpose':'fenced_migration'}, actor=actor, recovery_family=family)
    observe_recovery(connection, directory, intent, actor=actor, inventory=inventory)
    connection.execute(text('SELECT nextval(pg_get_serial_sequence(:table_name, :column_name))'), {'table_name':'"'+cfg['schema_name']+'".historical_record', 'column_name':'uid'})
    # Actual process death: no context exit, rollback hook, outcome or gate release.
    os._exit(73)
"""


def _capture(cfg, family):
    with operator_session(cfg, isolation_level="REPEATABLE READ") as connection:
        with connection.begin():
            return capture_source_contract(
                connection,
                schema_name=cfg["schema_name"],
                target=service.inventory_target(cfg),
                source_version="0.0.0-fixture",
                recovery_family=family,
            )


def test_native_archive_commands_retain_the_closed_database_and_allocation_floors(
    historical_source, tmp_path
):
    from pathlib import Path

    import yaml
    from typer.testing import CliRunner

    from daylily_tapdb.cli import framework_app
    from daylily_tapdb.cli.db_config import get_db_config
    from daylily_tapdb.migration_identity import write_json_receipt

    fixture, settings, engine = historical_source
    engine.dispose()
    # Use the fixture's actual historical schema in both CLI configurations.
    raw = yaml.safe_load(Path(fixture["config_path"]).read_text())
    raw["target"]["schema_name"] = fixture["schema_name"]
    source_file, control_file = tmp_path / "source.yaml", tmp_path / "control.yaml"
    for path, database in (
        (source_file, fixture["database"]),
        (control_file, "postgres"),
    ):
        raw["target"]["database"] = database
        path.write_text(yaml.safe_dump(raw))
        path.chmod(0o600)
    cfg = get_db_config(config_path=source_file)
    control_cfg = get_db_config(config_path=control_file)
    directory = service.receipts_directory(settings)
    directory.mkdir(parents=True)
    source = _capture(cfg, None)
    family = build_recovery_family(
        family_id=str(uuid4()),
        origin_inventory=source["sequence_inventory"],
        receipts_dirs=[directory],
    )
    reviewed = _capture(cfg, family)
    backup = service.create_backup(
        cfg, settings, source_contract=reviewed, recovery_family=family
    )
    no_family = tmp_path / "unbound.json"
    contract = tmp_path / "bound.json"
    result = tmp_path / "backup.json"
    write_json_receipt(no_family, source)
    write_json_receipt(contract, reviewed)
    write_json_receipt(result, backup.to_payload())
    runner = CliRunner()

    def archive(*argv, expected=0, config=source_file, error=None):
        response = runner.invoke(
            framework_app,
            ["--config", str(config), "--json", "db", "archive", *map(str, argv)],
        )
        assert response.exit_code == expected, response.output + repr(
            response.exception
        )
        if error:
            assert error in response.output
        if expected == 0:
            return json.loads(response.stdout)

    gate = tmp_path / "gate.json"
    fence = [
        "fence",
        "--control-config",
        control_file,
        "--receipts-dir",
        directory,
        "--receipt",
        gate,
        "--source-contract",
    ]
    archive(*fence, no_family, expected=2)
    archive(*fence, contract, config=control_file, expected=2)
    assert archive(*fence, contract)["phase"] == "planned"
    assert not gate.exists()
    acquired = archive(*fence, contract, "--apply")
    assert acquired["phase"] == "acquired"
    archive(*fence, contract, expected=2)

    retained = tmp_path / "archive.json"

    def retain(*, fence_path=gate, source_path=contract, backup_path=result, **options):
        return archive(
            "retain",
            "--fence",
            fence_path,
            "--source-contract",
            source_path,
            "--backup-result",
            backup_path,
            "--receipts-dir",
            directory,
            "--backup-receipts-dir",
            directory,
            "--receipt",
            retained,
            **options,
        )

    retain(config=control_file, expected=2, error="same database state")
    retain(source_path=no_family, expected=2, error="explicit recovery family")
    for change, message in (
        ({"dry_run": True}, "completed native backup"),
        ({"receipt_id": None}, "native successful create receipt"),
        ({"manifest": {}}, "source contract differs"),
    ):
        incomplete = tmp_path / (next(iter(change)) + ".json")
        write_json_receipt(incomplete, {**backup.to_payload(), **change})
        retain(backup_path=incomplete, expected=2, error=message)
    evidence = retain()
    assert evidence["backup_receipt_id"] == backup.receipt_id
    restore = [
        "restore-plan",
        "--archive",
        retained,
        "--receipt",
        tmp_path / "plan.json",
    ]
    archive(*restore, expected=2)
    archive(*restore, "--generation-quarantine", gate, expected=2)
    with operator_session(control_cfg, isolation_level="REPEATABLE READ") as control:
        plan = build_writer_fence_takeover_plan(
            control,
            target=service.inventory_target(cfg),
            receipts_dir=directory,
            fence_intent_receipt_id=acquired["intent_receipt_id"],
            recovery_family=family,
        )
        assert plan["observed_connections_allowed"] is False
        quarantine = apply_writer_fence_takeover(
            control,
            plan,
            target_connection_factory=lambda: operator_session(
                cfg, isolation_level="REPEATABLE READ"
            ),
            receipts_dir=directory,
        )
    closed = tmp_path / "quarantine.json"
    write_json_receipt(closed, quarantine)
    retain(fence_path=closed, expected=2, error="native closed database")
    retain(expected=2, error="released or superseded")
    restoration = archive(*restore, "--generation-quarantine", closed)
    assert restoration["generation_quarantines"] == [quarantine["sha256"]]
    assert restoration["opens_gate"] is False
    assert all(floor in restoration["floors"] for floor in evidence["retained_floors"])


def _kill_and_take_over(cfg, control_cfg, family, directory):
    killed = subprocess.run(
        [sys.executable, "-c", CHILD],
        input=json.dumps(
            {
                "cfg": cfg,
                "control": control_cfg,
                "family": family,
                "directory": str(directory),
            }
        ),
        text=True,
        capture_output=True,
        timeout=30,
        env=os.environ.copy(),
        check=False,
    )
    assert killed.returncode == 73, killed.stderr
    origin = next(
        row
        for row in reversed(read_receipts(directory))
        if row.detail.get("phase") == "acquire_intent"
    )
    with operator_session(control_cfg, isolation_level="REPEATABLE READ") as control:
        plan = build_writer_fence_takeover_plan(
            control,
            target=service.inventory_target(cfg),
            receipts_dir=directory,
            fence_intent_receipt_id=origin.receipt_id,
            recovery_family=family,
        )
        assert plan["observed_connections_allowed"] is False
        quarantine = apply_writer_fence_takeover(
            control,
            plan,
            target_connection_factory=lambda: operator_session(
                cfg, isolation_level="REPEATABLE READ"
            ),
            receipts_dir=directory,
        )
    assert quarantine["phase"] == "quarantined"
    assert quarantine["old_operation_outcome"] == "unresolved_observed_only"
    events = read_receipts(directory)
    observed = [
        row
        for row in events
        if row.operation == "identity_recovery"
        and row.detail.get("phase") == "reconciled_observed"
    ]
    assert observed and observed[-1].detail["prior_transaction_outcome"] == "unknown"
    return quarantine


@pytest.mark.parametrize("separate_source", [False, True])
def test_subprocess_death_then_two_replacements_retain_every_family_floor(
    historical_source, tmp_path, pg_instance, separate_source
):
    cfg, settings, engine = historical_source
    initial = _capture(cfg, None)
    engine.dispose()
    settings_a = dict(settings, config_dir=str(tmp_path / "replacement-a"))
    settings_b = dict(settings, config_dir=str(tmp_path / "replacement-b"))
    roots = [
        service.receipts_directory(item) for item in (settings, settings_a, settings_b)
    ]
    for root in roots:
        root.mkdir(parents=True)
    family = build_recovery_family(
        family_id=str(uuid4()),
        origin_inventory=initial["sequence_inventory"],
        receipts_dirs=roots,
    )
    source_contract = _capture(cfg, family)
    backup = service.create_backup(
        cfg, settings, source_contract=source_contract, recovery_family=family
    )
    # This explicitly named initdb-created control DB is part of the fixture.
    control_cfg = dict(cfg, database="postgres")
    current_cfg = cfg
    previous_floor = source_contract["sequence_inventory"]["sequences"][0][
        "allocated_floor"
    ]
    for index, destination_settings in enumerate((settings_a, settings_b)):
        quarantine = _kill_and_take_over(current_cfg, control_cfg, family, roots[index])
        actual = _capture(current_cfg, family)
        source_floor = actual["sequence_inventory"]["sequences"][0]["allocated_floor"]
        assert source_floor > previous_floor
        assert not recovery_family_state(family)["pending"]
        destination = "family_restore_" + uuid4().hex[:12]
        options = verify.RestoreOptions(target_database=destination)
        evidence = {
            "purpose": "fenced_source_recovery",
            "source_contract": actual,
            "source_receipts_dir": str(roots[index]),
            "recovery_family": family,
        }
        # A relocation uses the destination control database for local
        # preflight. The old writer and its control session remain separate.
        relocation = None
        destination_cfg = current_cfg
        destination_control = control_cfg
        if separate_source:
            relocation = verify.RelocationSource(current_cfg, control_cfg)
            destination_cfg = dict(cfg, database=pg_instance["database"])
            destination_control = destination_cfg
            with pytest.raises(
                verify.BackupVerificationError, match="fenced source recovery"
            ):
                verify.plan_restore(
                    destination_cfg,
                    destination_settings,
                    backup_id=backup.backup_id,
                    options=options,
                    recovery_source={"purpose": "isolated_rehearsal"},
                    control_cfg=destination_control,
                    relocation=relocation,
                )
        plan = verify.plan_restore(
            destination_cfg,
            destination_settings,
            backup_id=backup.backup_id,
            options=options,
            recovery_source=evidence,
            control_cfg=destination_control,
            relocation=relocation,
            quarantine_receipt=quarantine,
        )
        assert plan.ok, plan.to_payload()
        if separate_source:
            assert "password" not in json.dumps(plan.recovery["relocation"])
            rebound = verify.RelocationSource(
                current_cfg, dict(control_cfg, database=pg_instance["database"])
            )
            with pytest.raises(verify.RestoreStageStaleError):
                verify.restore_backup(
                    destination_cfg,
                    destination_settings,
                    backup_id=backup.backup_id,
                    options=options,
                    recovery_source=evidence,
                    control_cfg=destination_control,
                    relocation=rebound,
                    quarantine_receipt=quarantine,
                    plan_fingerprint=plan.plan_fingerprint,
                )
        restored = verify.restore_backup(
            destination_cfg,
            destination_settings,
            backup_id=backup.backup_id,
            options=options,
            recovery_source=evidence,
            control_cfg=destination_control,
            relocation=relocation,
            quarantine_receipt=quarantine,
            plan_fingerprint=plan.plan_fingerprint,
        )
        assert restored.ok, restored.to_payload()
        assert restored.principal_binding_required
        intent = next(
            item.detail
            for item in read_receipts(roots[index + 1])
            if item.operation == "identity_recovery"
            and item.detail["phase"] == "intent"
        )
        # Later generations contribute floors, while import and interrupted
        # reconciliation must use the archive's own sequence mapping.
        assert actual["sequence_inventory"] in intent["inventories"]
        assert intent["inventories"][-1] == source_contract["sequence_inventory"]
        current_cfg = dict(cfg, database=destination)
        after = _capture(current_cfg, family)
        assert (
            sequence_next_value(after["sequence_inventory"]["sequences"][0])
            > source_floor
        )
        assert (
            after["identity_inventory"]["tables"]
            == source_contract["identity_inventory"]["tables"]
        )
        previous_floor = source_floor
    state = recovery_family_state(family)
    assert len(state["members"]) == 3
    assert not state["pending"]
    assert max(item["value"] for item in state["floors"]) > previous_floor
