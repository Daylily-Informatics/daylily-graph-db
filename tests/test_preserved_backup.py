"""Native continuity with uncalled values, without a live PostgreSQL writer."""

import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from daylily_tapdb.identity_inventory import seal_receipt
from daylily_tapdb.migration19 import (
    BackupRecovery,
    Migration,
    RecoveryError,
    adopt,
    engine,
    journal,
    reservations,
)
from daylily_tapdb.migration19.cutoff import cutoff_evidence, verify_handoff
from daylily_tapdb.migration19.reservations import Reservation, confirm_positions
from daylily_tapdb.security_context import Attribution
from daylily_tapdb.sequences import sequence_definition
from tests.test_migration_run import recovery as recovery
from tests.test_sequence_protection import inventory, state

NAME = "gx_instance_seq"


def uncalled(assigned):
    return state(
        name=NAME,
        mapping={"kind": "prefix", "prefix": "GX"},
        increment_by=1,
        start_value=1,
        min_value=1,
        last_value=41,
        is_called=False,
        allocated_floor=None,
        assigned_floor=assigned,
    )


@pytest.mark.parametrize("assigned", [26, None])
def test_keep_reserved_next_out_of_consumption(assigned):
    seq = uncalled(assigned)
    frozen = inventory(seq)
    selected = Reservation(assigned_floor=assigned, advance_floor=40, next_value=41)
    floors = {NAME: 41}
    prior = confirm_positions(
        {NAME: selected}, {NAME: seq}, frozen, floors, {NAME: sequence_definition(seq)}
    )
    result = cutoff_evidence("frozen_source", frozen, floors, preserved=prior)
    assert result["euid_cutoff"] == {}
    assert result["euid_next"] == {NAME: 41}
    assert result["preserved_reservations"][NAME]["assigned_floor"] == assigned
    verify_handoff(frozen, result["euid_next"], preserved=prior)
    with pytest.raises(RecoveryError):
        cutoff_evidence("frozen_source", frozen, floors)
    with pytest.raises(RecoveryError):
        cutoff_evidence({NAME: 40}, frozen, floors, preserved=prior)
    with pytest.raises(RecoveryError):
        cutoff_evidence(
            {},
            frozen,
            floors,
            advances=[{"name": NAME, "next_value": 42}],
            preserved=prior,
        )
    for value in (40, 42):
        with pytest.raises(RecoveryError):
            cutoff_evidence({}, frozen, {NAME: value}, preserved=prior)


@pytest.mark.parametrize(
    "changes",
    [
        {"cache_size": 2},
        {"assigned_floor": None},
        {"last_value": 42},
        {"mapping": {"kind": "prefix", "prefix": "TX"}},
        {"last_value": 40, "is_called": True, "allocated_floor": 40},
    ],
)
def test_changed_or_called_state_cannot_claim_a_prior_reservation(changes):
    seq = uncalled(26)
    wanted = Reservation(assigned_floor=26, advance_floor=40, next_value=41)
    with pytest.raises(RecoveryError):
        confirm_positions(
            {NAME: wanted},
            {NAME: seq},
            inventory({**seq, **changes}),
            {NAME: 41},
            {NAME: sequence_definition(seq)},
        )


@pytest.fixture
def interrupted(tmp_path, recovery, monkeypatch):
    _, family, original = recovery
    seq = uncalled(26)
    frozen = inventory(seq)
    member = {k: frozen[k] for k in ("target", "physical_target")}
    path = tmp_path / "pending.sqlite"
    prior, op = str(uuid4()), str(uuid4())
    prior_receipt = tmp_path / "release-intent.json"
    captured = tmp_path / "capture.json"
    captured.write_text(json.dumps(frozen))
    advances = [{"name": NAME, "floor": 40, "next_value": 41}]
    retained = [{"name": NAME, "value": 41, "source": "sequence_advance_intent"}]
    original_intent = SimpleNamespace(
        path=tmp_path / "advance.json",
        sequence=3,
        operation="sequence_advance",
        receipt_id="advance",
        detail={
            "phase": "intent",
            "floors": retained,
            "plan": {"sha256": "native", "advances": advances, "inventory": frozen},
        },
    )
    application = seal_receipt(
        {
            "schema_version": "tapdb-sequence-apply/v1",
            "phase": "committed",
            "inventory": frozen,
            "plan_sha256": "native",
            "intent_receipt_id": "advance",
            "floors": retained,
        }
    )
    original_commit = SimpleNamespace(
        path=tmp_path / "commit.json",
        sequence=5,
        operation="sequence_advance",
        receipt_id="commit",
        detail={"phase": "committed", "result": application},
    )
    intent = SimpleNamespace(
        path=prior_receipt,
        sequence=6,
        receipt_id="release-intent",
        operation="sequence_writer_fence",
        detail={
            "phase": "release_intent",
            "committed_result": application,
            "result_sha256": application["sha256"],
        },
    )
    released = SimpleNamespace(
        path=tmp_path / "released.json",
        operation="sequence_writer_fence",
        detail={
            "phase": "released",
            "receipt": {
                "intent_receipt_id": intent.receipt_id,
                "result_sha256": application["sha256"],
            },
        },
    )
    entries = [original_intent, original_commit, intent, released]
    monkeypatch.setattr(
        reservations, "read_fence_history", Mock(return_value=(entries, {}))
    )
    adopt(
        path,
        {
            **original,
            "members": [member],
            "member": member,
            "definitions": [sequence_definition(seq)],
            "floors": [{"name": NAME, "value": 40}],
        },
        actor="owner",
    )
    target = Mock()
    target.target.return_value = member["target"]
    target.cfg = {"issuance_profile": original["issuer"]}
    target.identity.return_value = {"sequence_mappings": {}}
    target.inspect.return_value = {
        "member": member,
        "sql": {"release": "20.0.1", "status": "apply"},
    }
    actor = Attribution("human", "operator", "owner", "migration", str(uuid4()), op)
    with journal(path, family, "owner", write=True) as log:
        log.start(prior, {"family": family, "release": "19.0.1"}, generation=0)
        attempt = log.intent(prior, "allocators", generation=log.current().generation)
        log.reserve(
            prior,
            "allocators",
            attempt=attempt,
            sequences=[seq],
            floors=[{"name": NAME, "value": 41}],
        )
        log.finish(
            prior,
            "allocators",
            {
                "member": member,
                "release": "released",
                "fence": str(tmp_path),
                "attempt": attempt,
                "advances": [{"name": NAME, "floor": 40, "next_value": 41}],
            },
            attempt=attempt,
            terminal=True,
        )
        runner = Migration(
            log=log,
            target=target,
            source=None,
            attribution=actor,
            work=tmp_path,
            mode="internal",
            euid_cutoff="frozen_source",
        )
        monkeypatch.setattr(engine, "__version__", "20.0.1")
        plan = runner.prepare()
        log.start(op, plan, generation=plan["generation"])
        attempt = log.intent(
            op, "target_quarantine", generation=log.current().generation
        )
        log.finish(
            op,
            "target_quarantine",
            {"member": member, "status": "quarantined"},
            attempt=attempt,
        )
        attempt = log.intent(op, "backup", generation=log.current().generation)
        log.interrupted(
            op,
            "backup",
            attempt,
            f"{NAME} has ambiguous consumption. Supply an independently reviewed euid_cutoff",
        )
        decision = BackupRecovery(
            format="tapdb-preserved-backup/v1",
            operation=op,
            family=family,
            generation=log.current().generation,
            attempt=attempt,
            original_release="20.0.1",
            successor_release="20.0.2",
            authorization="owner",
            prior_operation=prior,
            prior_receipt=prior_receipt,
            inventory=captured,
            reservations={
                NAME: {"assigned_floor": 26, "advance_floor": 40, "next_value": 41}
            },
        )
        rollback = tmp_path / "no-commit.json"
        rollback.write_text(
            json.dumps(
                {
                    "format": "tapdb-no-commit/19",
                    "operation": op,
                    "family": family,
                    "target": member,
                    "source": member,
                    "stage": "backup",
                    "attempt": attempt,
                    "operator": "owner",
                    "outcome": "not_started",
                    "native_evidence": str(captured),
                }
            )
        )
        monkeypatch.setattr(engine, "__version__", decision.successor_release)
        yield (
            runner,
            plan,
            dict(
                stage="backup",
                attempt=attempt,
                rollback=rollback,
                preserved_backup=decision,
            ),
        )


def test_exact_successor_preserves_plan_and_quarantine(interrupted, monkeypatch):
    runner, plan, args = interrupted
    log, op = runner.log, runner.op
    original = log.current()
    runner.reconcile(plan, dry_run=True, **args)
    assert log.current() == original
    runner.reconcile(plan, **args)
    assert log.operation(op)["request"] == plan
    assert log.current().floors == original.floors and log.current().active == op
    assert log.results(op)["target_quarantine"]["status"] == "quarantined"
    assert log.recovery(op)["preserved_reservations"][NAME]["next_value"] == 41
    with pytest.raises(RecoveryError):
        runner.reconcile(plan, **args)
    monkeypatch.setattr(engine, "__version__", "20.0.3")
    with pytest.raises(RecoveryError):
        runner.run(plan, resume=True)
    monkeypatch.setattr(engine, "__version__", "20.0.2")
    runner.target.backup.side_effect = RecoveryError("fixture stop before export")
    with pytest.raises(RecoveryError, match="fixture stop"):
        runner.run(plan, resume=True)
    runner.target.quarantine.assert_not_called()
    assert (
        runner.target.backup.call_args.kwargs["preserved"][NAME]["retained_floor"] == 41
    )


@pytest.mark.parametrize(
    "change",
    [
        {"generation": 0},
        {"attempt": 9},
        {"authorization": ""},
        {"family": str(uuid4())},
        {"successor_release": "20.0.3"},
    ],
)
def test_no_partial_release_change(interrupted, change):
    runner, plan, args = interrupted
    before = runner.log.current()
    args["preserved_backup"] = args["preserved_backup"].model_copy(update=change)
    with pytest.raises(RecoveryError):
        runner.reconcile(plan, **args)
    assert runner.log.current() == before
    assert runner.log.operation(runner.op)["status"] == "pending"


def test_preserved_successor_sql_is_separately_reviewed(
    interrupted, monkeypatch, tmp_path
):
    from contextlib import nullcontext

    runner, plan, backup_args = interrupted
    log, op, target = runner.log, runner.op, runner.target
    member = plan["active_member"]
    runner.reconcile(plan, **backup_args)
    saved = log.recovery(op)["preserved_reservations"]
    position = {
        "member": member,
        "euid_next": {NAME: 41},
        "preserved_reservations": saved,
    }
    target.backup.return_value = {
        **position,
        "archive": "retained",
        "pg_dump": 0,
        "euid_cutoff": {},
    }
    target.allocate.return_value = {**position, "release": "released"}
    target.update.side_effect = RecoveryError(
        "The installed SQL plan changed. Replan under the writer controls."
    )
    with pytest.raises(RecoveryError, match="installed SQL plan changed"):
        runner.run(plan, resume=True)
    original = log.current()
    attempt = log.operation(op)["attempt"]
    monkeypatch.setattr(engine, "__version__", "20.0.5")
    sql = {
        "release": "20.0.5",
        "status": "apply",
        "migrations": ["managed"],
        "indexes": [],
    }
    target.exclusive.return_value = nullcontext()
    target.inspect.return_value = {"member": member, "sql": sql}
    proposal = runner.replan_sql(plan, attempt=attempt)
    assert log.current() == original
    target.exclusive.assert_called_once_with(member)
    report = tmp_path / "proposal.json"
    report.write_text(json.dumps(proposal))
    decision = {
        "format": "tapdb-sql-approval/v1",
        "proposal": str(report),
        "authorization": "owner",
        **{
            key: proposal[key]
            for key in (
                "operation",
                "family",
                "generation",
                "attempt",
                "recovery_generation",
                "original_release",
                "backup_release",
                "successor_release",
                "sql",
            )
        },
    }
    approval = tmp_path / "approval.json"
    rollback = tmp_path / "sql-stop.json"
    rollback.write_text(
        json.dumps(
            {
                **json.loads(backup_args["rollback"].read_text()),
                "stage": "sql",
                "attempt": attempt,
                "native_evidence": str(report),
            }
        )
    )
    args = dict(stage="sql", attempt=attempt, rollback=rollback, approved_sql=approval)
    for changed in (
        {"recovery_generation": -1},
        {"generation": 0},
        {"authorization": ""},
        {"sql": plan["sql"]},
    ):
        approval.write_text(json.dumps({**decision, **changed}))
        with pytest.raises(RecoveryError):
            runner.reconcile(plan, **args)
        assert log.current() == original
    approval.write_text(json.dumps(decision))
    runner.reconcile(plan, **args)
    assert log.operation(op)["request"] == plan
    assert log.operation(op)["status"] == "sql_recovery_ready"
    assert log.sql_recovery(op)["proposal"] == proposal
    monkeypatch.setattr(engine, "__version__", "20.0.2")
    with pytest.raises(RecoveryError):
        runner.run(plan, resume=True)
    monkeypatch.setattr(engine, "__version__", "20.0.5")
    target.update.side_effect = RecoveryError("stop at SQL")
    with pytest.raises(RecoveryError, match="stop at SQL"):
        runner.run(plan, resume=True)
    target.update.assert_called_with(member, sql)
    target.backup.assert_called_once()
    target.allocate.assert_called_once()
    target.quarantine.assert_not_called()
