"""Recovery history cannot forget reserved identifiers after failed attempts."""

import json
import os
from copy import deepcopy

import pytest

from daylily_tapdb.backup import recovery
from daylily_tapdb.backup.errors import BackupVerificationError
from daylily_tapdb.backup.manifest import SequenceState
from daylily_tapdb.backup.receipts import Actor, read_receipts, write_receipt
from daylily_tapdb.backup.recovery import (
    begin_recovery,
    build_recovery_family,
    finish_recovery,
    require_retained_definitions,
    retained_recovery_state,
    source_recovery_state,
)
from daylily_tapdb.identity_inventory import seal_receipt

TARGET = {
    "engine_type": "local",
    "host": "localhost",
    "port": 5432,
    "database": "recovery_test",
    "schema_name": "history",
    "config_identity": "/test/tapdb.yaml",
    "domain_code": "Z",
    "owner_repo_name": "daylily-tapdb",
}
ACTOR = Actor(surface="cli", username="test-operator")


def inventory(*, name="history_uid_seq", last=22, called=True):
    return seal_receipt(
        {
            "schema_version": "tapdb-sequence-inventory/v1",
            "schema_name": "history",
            "target": TARGET,
            "physical_target": {
                "database": "recovery_test",
                "database_oid": 123,
                "server_address": "127.0.0.1",
                "server_port": 5432,
            },
            "sequence_mappings": {},
            "missing_generators": [],
            "sequences": [
                {
                    "name": name,
                    "last_value": last,
                    "is_called": called,
                    "increment_by": 7,
                    "min_value": 1,
                    "max_value": 1000,
                    "start_value": 1,
                    "cache_size": 1,
                    "cycle": False,
                    "owner": "test-operator",
                    "dependencies": [],
                    "mapping": {
                        "kind": "owned_column",
                        "columns": [
                            {
                                "schema_name": "history",
                                "table_name": "history",
                                "column_name": "uid",
                                "dependency_type": "i",
                            }
                        ],
                    },
                    "assigned_floor": 15,
                    "allocated_floor": last if called else None,
                }
            ],
        }
    )


@pytest.mark.parametrize(("called", "expected"), [(False, 22), (True, 29)])
def test_complete_manifest_sequence_uses_shared_non_unit_increment(called, expected):
    state = SequenceState.from_payload(inventory(called=called)["sequences"][0])
    assert state.next_value == expected
    assert SequenceState.from_payload(state.to_payload()) == state


def test_old_manifest_sequence_does_not_assume_increment_one():
    assert SequenceState("historical_generator", 100, True).next_value is None


def _intent_with_evidence(root):
    return begin_recovery(
        root,
        target=TARGET,
        inventories=[inventory()],
        actor=ACTOR,
        evidence={
            "purpose": "isolated_rehearsal",
            "source_contract": {"identity_inventory": {"label": "source-one"}},
        },
    )


def test_allocator_reads_reuse_only_current_content_within_operation(
    tmp_path, monkeypatch
):
    intent = _intent_with_evidence(tmp_path)
    parse = recovery._try_parse
    parsed = []

    def count(path, **kwargs):
        parsed.append(path)
        return parse(path, **kwargs)

    monkeypatch.setattr(recovery, "_try_parse", count)
    with recovery._recovery_reads():
        first = recovery._allocator_history(tmp_path)[0]
        assert first.checksum() == intent["intent_sha256"]
        assert "evidence" not in first.detail
        first.detail["floors"].clear()
        with recovery._recovery_reads():
            second = recovery._allocator_history(tmp_path)[0]
        assert second.detail["floors"] == intent["floors"]
        assert parsed == [first.path]
        assert recovery._history(tmp_path)[0].detail["evidence"] == intent["evidence"]
    with recovery._recovery_reads():
        assert (
            recovery._allocator_history(tmp_path)[0].checksum()
            == intent["intent_sha256"]
        )
        assert parsed == [first.path, first.path]
        finish_recovery(tmp_path, intent, phase="aborted", actor=ACTOR)
        assert retained_recovery_state(tmp_path, target=TARGET)["pending"] == {}


@pytest.mark.parametrize("change", ["same_size", "head", "encoding"])
def test_allocator_reads_keep_chain_and_encoding_semantics(tmp_path, change):
    from daylily_tapdb.backup.receipts import HEAD_FILENAME

    intent = _intent_with_evidence(tmp_path)
    with recovery._recovery_reads():
        original = recovery._history(tmp_path)[0]
        path = original.path
        if change == "head":
            path = tmp_path / HEAD_FILENAME
            head = json.loads(path.read_text())
            head["sha256"] = "0" * 64
            path.write_text(json.dumps(head))
        else:
            metadata = path.stat()
            path.chmod(0o600)
            if change == "encoding":
                path.write_text(
                    json.dumps(original.to_payload(), separators=(",", ":"))
                )
                row = recovery._allocator_history(tmp_path)[0]
                assert row.checksum() == intent["intent_sha256"]
                return
            path.write_bytes(path.read_bytes().replace(b"source-one", b"source-two"))
            os.utime(path, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
        with pytest.raises(BackupVerificationError, match="chain is invalid"):
            recovery._allocator_history(tmp_path)


def test_ambiguous_recovery_retains_floors_and_requires_reconciliation(tmp_path):
    intent = begin_recovery(
        tmp_path,
        target=TARGET,
        inventories=[inventory()],
        evidence={"purpose": "isolated_rehearsal"},
        actor=ACTOR,
    )
    finish_recovery(
        tmp_path,
        intent,
        phase="ambiguous",
        actor=ACTOR,
        reservations=[
            {"name": "history_uid_seq", "value": 50, "source": "aborted_probe"}
        ],
    )
    state = retained_recovery_state(tmp_path, target=TARGET, require_terminal=False)
    assert state["pending"]
    assert max(item["value"] for item in state["floors"]) == 50
    with pytest.raises(BackupVerificationError, match="reconciliation"):
        begin_recovery(
            tmp_path,
            target=TARGET,
            inventories=[inventory()],
            evidence={"purpose": "isolated_rehearsal"},
            actor=ACTOR,
        )


def test_failed_recovery_floors_survive_a_later_attempt(tmp_path):
    first = begin_recovery(
        tmp_path,
        target=TARGET,
        inventories=[inventory(last=50)],
        evidence={"purpose": "fenced_migration"},
        actor=ACTOR,
    )
    finish_recovery(tmp_path, first, phase="aborted", actor=ACTOR)
    second = begin_recovery(
        tmp_path,
        target=TARGET,
        inventories=[inventory(last=22)],
        evidence={"purpose": "fenced_migration"},
        actor=ACTOR,
    )
    assert max(item["value"] for item in second["floors"]) == 50
    assert len(second["inventories"]) == 2


def test_journal_also_retains_shared_allocator_reservations(tmp_path):
    current = inventory()
    write_receipt(
        tmp_path,
        operation="sequence_advance",
        status="intent",
        actor=ACTOR,
        detail={
            "plan": {"target": TARGET},
            "floors": [
                {"name": "history_uid_seq", "value": 99, "source": "reservation"}
            ],
        },
    )
    intent = begin_recovery(
        tmp_path,
        target=TARGET,
        inventories=[current],
        evidence={"purpose": "fenced_migration"},
        actor=ACTOR,
    )
    assert max(item["value"] for item in intent["floors"]) == 99


def test_generator_created_after_backup_cannot_be_silently_skipped():
    with pytest.raises(BackupVerificationError, match="missing"):
        require_retained_definitions(inventory(), [inventory(name="later_uid_seq")])


def test_retained_generator_definition_change_is_blocking():
    current = inventory()
    changed = deepcopy(current)
    changed["sequences"][0]["increment_by"] = 3
    with pytest.raises(BackupVerificationError, match="definition changed"):
        require_retained_definitions(changed, [current])


def test_corrupt_or_truncated_receipts_block_recovery(tmp_path):
    intent = begin_recovery(
        tmp_path,
        target=TARGET,
        inventories=[inventory()],
        evidence={"purpose": "isolated_rehearsal"},
        actor=ACTOR,
    )
    finish_recovery(tmp_path, intent, phase="aborted", actor=ACTOR)
    last = read_receipts(tmp_path)[-1].path
    last.unlink()
    with pytest.raises(BackupVerificationError, match="invalid"):
        retained_recovery_state(tmp_path, target=TARGET)


def test_outcome_must_match_its_persisted_intent(tmp_path):
    intent = begin_recovery(
        tmp_path,
        target=TARGET,
        inventories=[inventory()],
        evidence={"purpose": "isolated_rehearsal"},
        actor=ACTOR,
    )
    with pytest.raises(BackupVerificationError, match="durable receipt"):
        finish_recovery(
            tmp_path,
            dict(intent, intent_sha256="altered"),
            phase="aborted",
            actor=ACTOR,
        )


def test_old_dump_alone_does_not_prove_lost_database_recovery(tmp_path):
    with pytest.raises(BackupVerificationError, match="old dump"):
        begin_recovery(
            tmp_path,
            target=TARGET,
            inventories=[inventory()],
            evidence={"purpose": "lost_database"},
            actor=ACTOR,
        )


def test_source_journal_retains_attempt_reservations_and_new_generator_definitions(
    tmp_path,
):
    source_dir = tmp_path / "source-journal"
    source_dir.mkdir()
    later = inventory(name="later_uid_seq", last=22)
    from daylily_tapdb.sequences import (
        build_sequence_advance_plan,
        record_sequence_advance_outcome,
    )

    plan = build_sequence_advance_plan(
        later,
        floors=[{"name": "later_uid_seq", "value": 77, "source": "prior_attempt"}],
    )
    saved = write_receipt(
        source_dir,
        operation="sequence_advance",
        status="intent",
        actor=ACTOR,
        detail={
            "phase": "intent",
            "plan": plan,
            "floors": [
                {
                    "name": "later_uid_seq",
                    "value": 78,
                    "source": "sequence_advance_intent",
                }
            ],
        },
    )
    source = source_recovery_state(source_dir, target=TARGET)
    assert source["inventories"] == [later]
    assert source["floors"][0]["value"] == 78
    assert len(source["state_sha256"]) == 64
    with pytest.raises(BackupVerificationError, match="retained generator is missing"):
        require_retained_definitions(inventory(), source["inventories"])

    destination_dir = tmp_path / "replacement-journal"
    destination_dir.mkdir()
    family = build_recovery_family(
        family_id="01111111-2222-4333-8444-555555555555",
        origin_inventory=later,
        receipts_dirs=[source_dir, destination_dir],
    )
    record_sequence_advance_outcome(
        seal_receipt(
            {
                "schema_version": "tapdb-sequence-apply/v1",
                "phase": "applied_pending_commit",
                "plan_sha256": plan["sha256"],
                "intent_receipt_id": saved.receipt_id,
                "inventory": later,
                "verification": {},
                "floors": source["floors"],
            }
        ),
        receipts_dir=source_dir,
        outcome="rolled_back",
        actor="test-operator",
    )
    destination = dict(TARGET, database="replacement_test")
    intent = begin_recovery(
        destination_dir,
        target=destination,
        inventories=[later],
        floors=source["floors"],
        evidence={
            "purpose": "fenced_source_recovery",
            "source_receipts_dir": str(source_dir),
            "source_recovery_state_sha256": source["state_sha256"],
        },
        actor=ACTOR,
        recovery_family=family,
    )
    assert max(row["value"] for row in intent["floors"]) == 78


def test_missing_source_journal_is_not_an_empty_source_history(tmp_path):
    for path in ("relative-journal", tmp_path / "absent-journal"):
        with pytest.raises(BackupVerificationError, match="existing absolute"):
            source_recovery_state(path, target=TARGET)


def test_unreconciled_source_attempt_cannot_authorize_replacement(tmp_path):
    begin_recovery(
        tmp_path,
        target=TARGET,
        inventories=[inventory()],
        evidence={"purpose": "fenced_migration"},
        actor=ACTOR,
    )
    with pytest.raises(BackupVerificationError, match="unresolved recovery"):
        source_recovery_state(tmp_path, target=TARGET)


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("session", "same-session"),
        ("database", "same-session"),
        ("unrecorded", "durable successful receipt"),
        ("foreign", "pending recovery lineage"),
        (None, None),
    ],
)
def test_reconciled_observation_keeps_prior_floors_without_claiming_commit(
    tmp_path, monkeypatch, change, error
):
    from daylily_tapdb import identity_inventory, sequence_fence, sequences
    from daylily_tapdb.backup.recovery import reconcile_recovery_observed

    previous = inventory(last=50)
    current = inventory(last=22)
    intent = begin_recovery(
        tmp_path,
        target=TARGET,
        inventories=[previous],
        evidence={"purpose": "fenced_migration"},
        actor=ACTOR,
    )
    session = {"pid": 112, "backend_start": "2026-12-13T00:00:00"}
    current_physical = current["physical_target"]
    quarantine = seal_receipt(
        {
            "schema_version": sequence_fence.TAKEOVER_VERSION,
            "phase": "quarantined",
            "target": TARGET,
            "physical_target": current_physical,
            "sequence_mappings": current["sequence_mappings"],
        }
    )
    if change != "unrecorded":
        write_receipt(
            tmp_path,
            actor=ACTOR,
            operation="sequence_writer_fence",
            status="quarantined",
            detail={"receipt": quarantine},
        )
    proof = seal_receipt(
        {
            "schema_version": "tapdb-writer-quarantine-verification/v1",
            "ok": True,
            "target": TARGET,
            "physical_target": current_physical,
            "source_receipts_dir": str(tmp_path),
            "connection_backend": session,
            "quarantine_sha256": quarantine["sha256"],
        }
    )
    monkeypatch.setattr(
        sequence_fence,
        "backend_identity",
        lambda conn: dict(session, pid=113) if change == "session" else session,
    )
    monkeypatch.setattr(
        identity_inventory,
        "physical_target",
        lambda conn, target: (
            dict(current_physical, database_oid=124)
            if change == "database"
            else current_physical
        ),
    )
    monkeypatch.setattr(
        sequences, "capture_sequence_inventory", lambda *a, **k: current
    )
    options = {
        "directory": tmp_path,
        "operation_id": "other" if change == "foreign" else intent["operation_id"],
        "actor": ACTOR,
        "quarantine_proof": proof,
    }
    if error:
        with pytest.raises(BackupVerificationError, match=error):
            reconcile_recovery_observed(object(), **options)
        assert retained_recovery_state(tmp_path, target=TARGET, require_terminal=False)[
            "pending"
        ]
    else:
        observed = reconcile_recovery_observed(object(), **options)
        assert observed.detail["prior_transaction_outcome"] == "unknown"
        assert observed.detail["phase"] == "reconciled_observed"
        assert observed.detail["inventories"] == [current]
        state = retained_recovery_state(tmp_path, target=TARGET)
        assert state["pending"] == {}
        assert max(floor["value"] for floor in state["floors"]) == 50


def test_reconciliation_never_reopens_a_generator_below_reserved_floor(
    tmp_path, monkeypatch
):
    from daylily_tapdb import sequences
    from daylily_tapdb.backup.recovery import reconcile_recovery

    options = {"directory": tmp_path, "actor": ACTOR, "writer_fence": {}}
    with pytest.raises(BackupVerificationError, match="intent was not found"):
        reconcile_recovery(object(), operation_id="unknown", **options)
    intent = begin_recovery(
        tmp_path,
        target=TARGET,
        inventories=[inventory(last=50)],
        evidence={"purpose": "fenced_migration"},
        actor=ACTOR,
    )
    observed = inventory(last=22)
    monkeypatch.setattr(
        sequences, "capture_sequence_inventory", lambda *a, **k: observed
    )
    seen = []
    monkeypatch.setattr(
        sequences,
        "validate_writer_fence",
        lambda conn, evidence, fence: seen.append(evidence),
    )
    with pytest.raises(BackupVerificationError, match="retained recovery floor"):
        reconcile_recovery(object(), operation_id=intent["operation_id"], **options)
    assert seen == [observed]
    assert retained_recovery_state(tmp_path, target=TARGET, require_terminal=False)[
        "pending"
    ]


@pytest.mark.parametrize(
    ("event", "error"),
    [
        ({"phase": "reconciled"}, "no matching intent"),
        ({"phase": "observed"}, "observation has no matching"),
        ({"phase": "unrecognized"}, "unknown recovery operation phase"),
        (
            {"phase": "intent", "schema_version": "unknown"},
            "unsupported recovery floor",
        ),
    ],
)
def test_well_formed_chain_cannot_waive_recovery_event_semantics(
    tmp_path, event, error
):
    from daylily_tapdb.backup.recovery import OPERATION_RECOVERY, RECOVERY_VERSION

    write_receipt(
        tmp_path,
        actor=ACTOR,
        operation=OPERATION_RECOVERY,
        status=event["phase"],
        detail={
            "schema_version": RECOVERY_VERSION,
            "target": TARGET,
            "operation_id": "unmatched",
            **event,
        },
    )
    with pytest.raises(BackupVerificationError, match=error):
        retained_recovery_state(tmp_path, target=TARGET)


def test_recovery_needs_explicit_evidence_and_a_terminal_outcome(tmp_path):
    with pytest.raises(BackupVerificationError, match="complete generator inventories"):
        begin_recovery(
            tmp_path,
            target=TARGET,
            inventories=[],
            evidence={"purpose": "fenced_migration"},
            actor=ACTOR,
        )
    intent = begin_recovery(
        tmp_path,
        target=TARGET,
        inventories=[inventory()],
        evidence={"purpose": "fenced_migration"},
        actor=ACTOR,
    )
    with pytest.raises(BackupVerificationError, match="outcome phase"):
        finish_recovery(tmp_path, intent, phase="unknown", actor=ACTOR)
    with pytest.raises(BackupVerificationError, match="requires observed"):
        finish_recovery(tmp_path, intent, phase="committed", actor=ACTOR)
    finish_recovery(tmp_path, intent, phase="aborted", actor=ACTOR)
    with pytest.raises(BackupVerificationError, match="not pending"):
        finish_recovery(tmp_path, intent, phase="aborted", actor=ACTOR)


def test_repeated_intents_keep_distinct_provenance_and_latest_inventory_last(tmp_path):
    from daylily_tapdb.backup.recovery import inventory_floors

    earlier = inventory(last=22)
    later = inventory(last=50)
    held = [
        {"name": "history_uid_seq", "value": 50, "source": source}
        for source in ("original reservation", "replacement reservation")
    ]
    expected = held + [
        floor
        for source in ("capture:0", "aborted")
        for item in (earlier, later)
        for floor in inventory_floors(item, source=f"{source}:{item['sha256']}")
    ]
    for index, current in enumerate(
        (earlier, later, earlier, earlier, earlier, earlier)
    ):
        intent = begin_recovery(
            tmp_path,
            target=TARGET,
            inventories=[current],
            floors=held,
            evidence={"purpose": "fenced_migration"},
            actor=ACTOR,
        )
        if index >= 2:
            assert intent["inventories"] == [later, earlier]
            assert len(intent["floors"]) == len(expected)
            assert all(floor in intent["floors"] for floor in expected)
        finish_recovery(
            tmp_path, intent, phase="aborted", actor=ACTOR, inventory=current
        )
    assert len(read_receipts(tmp_path)) == 12
