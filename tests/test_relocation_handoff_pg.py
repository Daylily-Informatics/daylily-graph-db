"""A planned handoff reaches owner-only quarantine with the original allocator."""

import json
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import yaml
from typer.testing import CliRunner

from daylily_tapdb import sequence_fence, sequences
from daylily_tapdb.backup.recovery import run_writer_handoff
from daylily_tapdb.backup.source_contract import validate_source_contract
from daylily_tapdb.cli import framework_app
from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.runtime_principal import operator_connection
from daylily_tapdb.sequence_fence import control_state
from tests.postgres_fences import disposable_postgres_target
from tests.test_community_observer_pg import observed, observer_target  # noqa: F401


def test_handoff_preview_skips_sessions_and_publication(monkeypatch, tmp_path):
    def unexpected_session():
        raise AssertionError("A preview must not open a writer session")

    plan = {"phase": "planned"}
    monkeypatch.setattr(
        "daylily_tapdb.sequences.plan_writer_handoff", lambda **inputs: plan
    )
    receipt = tmp_path / "preview.json"
    result = run_writer_handoff(
        receipt=receipt,
        receipts_dir=tmp_path,
        target={},
        control={},
        source_contract={},
        provider_contract=None,
        sessions=unexpected_session,
        apply=True,
        dry_run=True,
        reviewed_plan=None,
    )
    assert result == plan
    assert not receipt.exists()


def _handoff(cfg, control, tmp_path, observer=None):
    source, destination = tmp_path / "origin", tmp_path / "replacement"
    source.mkdir()
    destination.mkdir()
    family, contract = tmp_path / "family.json", tmp_path / "contract.json"
    command = ["--config", cfg["config_path"], "db"]

    def invoke(*args, success=True):
        result = CliRunner().invoke(framework_app, [*command, *map(str, args)])
        assert (result.exit_code == 0) == success, (result.output, result.exception)

    invoke(
        "identity",
        "inventory",
        "--source-version",
        "18.0.0",
        "--new-recovery-family-id",
        uuid4(),
        "--family-receipts-dir",
        source,
        "--family-receipts-dir",
        destination,
        "--family-receipt",
        family,
        "--receipt",
        contract,
    )
    common = ["--control-config", control["config_path"], "--receipts-dir", source]
    issuer = []
    if observer is not None:
        pin = tmp_path / "observer.json"
        pin.write_text(json.dumps(observer.pin), encoding="utf-8")
        issuer = [
            "--provider-contract",
            pin,
            "--observer-config",
            observer.observer_path,
        ]

    prepare = ["sequences", "handoff", *common, "--source-contract", contract]
    before, closed = tmp_path / "review.json", tmp_path / "closed.json"
    # No existing receipt, unregistered journal path or missing control file
    # can authorize a writer exit. The original source remains available.
    invoke(*prepare, *issuer, "--receipt", contract, success=False)
    for field in ("--control-config", "--receipts-dir"):
        missing = prepare.copy()
        missing[prepare.index(field) + 1] = tmp_path / "unavailable"
        invoke(*missing, *issuer, "--receipt", closed, success=False)
    invoke(*prepare, *issuer, "--receipt", closed, "--apply", success=False)
    assert not closed.exists()
    invoke(*prepare, *issuer, "--receipt", before)
    reviewed = [*prepare, *issuer, "--apply", "--preflight-receipt", before]
    invoke(*reviewed, "--receipt", before, success=False)
    invoke(*reviewed, "--receipt", tmp_path / "missing" / "closed.json", success=False)
    stale = tmp_path / "stale.json"
    stale.write_text("{}", encoding="utf-8")
    invoke(
        *prepare,
        *issuer,
        "--receipt",
        closed,
        "--apply",
        "--preflight-receipt",
        stale,
        success=False,
    )
    if issuer:
        invoke(*prepare, "--receipt", closed, success=False)
    invoke(*reviewed, "--receipt", closed)
    receipt = json.loads(closed.read_text())
    assert receipt["phase"] == "closed_for_relocation"
    assert receipt["plan_sha256"] == json.loads(before.read_text())["sha256"]
    with operator_connection(control, read_only=True) as connection:
        assert control_state(connection, receipt["target"])["datallowconn"] is False
    take = [
        "sequences",
        "reconcile",
        *common,
        *issuer,
        "--recovery-family",
        family,
        "--fence-intent-receipt-id",
        receipt["intent_receipt_id"],
    ]
    plan, final = tmp_path / "takeover.json", tmp_path / "quarantine.json"
    invoke(*take, "--receipt", plan)
    inventory = tmp_path / "final-inventory.json"
    with (
        patch.object(
            sequence_fence,
            "capture_identity_inventory",
            wraps=sequence_fence.capture_identity_inventory,
        ) as identities,
        patch.object(
            sequences,
            "capture_sequence_inventory",
            wraps=sequences.capture_sequence_inventory,
        ) as allocators,
    ):
        invoke(
            *take,
            "--receipt",
            final,
            "--apply",
            "--preflight-receipt",
            plan,
            "--source-version",
            "18.0.0",
            "--final-inventory",
            inventory,
        )
    assert identities.call_count == allocators.call_count == 1
    quarantine = json.loads(final.read_text())
    captured = json.loads(inventory.read_text())
    validate_source_contract(captured)
    assert captured["source_version"] == "18.0.0"
    for field in ("identity_inventory", "sequence_inventory", "recovery_family"):
        assert captured[field] == quarantine[field]
    assert "source_contract" not in quarantine
    assert quarantine["phase"] == "quarantined"
    assert quarantine["recovery_family"] == receipt["recovery_family"]
    assert quarantine["physical_target"] == receipt["physical_target"]
    assert quarantine["origin_fence_intent_receipt_id"] == receipt["intent_receipt_id"]
    assert (
        quarantine["sequence_inventory"]
        == json.loads(contract.read_text())["sequence_inventory"]
    )


def test_retire_split_owner_writer(observed, tmp_path):  # noqa: F811
    _handoff(observed.cfg, observed.control, tmp_path, observed)


def test_retire_local_writer(pg_instance, tmp_path):
    source = disposable_postgres_target(pg_instance, tmp_path)
    cfg = get_db_config(config_path=source["config_path"])
    raw = yaml.safe_load(Path(cfg["config_path"]).read_text())
    raw["target"]["database"] = "postgres"
    path = tmp_path / "control.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    path.chmod(0o600)
    with operator_connection(cfg) as connection:
        schema = cfg["schema_name"]
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        connection.exec_driver_sql(
            f'CREATE TABLE "{schema}".objects (uid bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY)'
        )
        connection.exec_driver_sql(f'INSERT INTO "{schema}".objects DEFAULT VALUES')
    _handoff(cfg, get_db_config(config_path=path), tmp_path)
