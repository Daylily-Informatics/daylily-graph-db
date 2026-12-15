"""Real process death and explicit operator-quarantine recovery, never cleanup proof."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from uuid import uuid4

import pytest
from sqlalchemy import text

from daylily_tapdb import sequence_fence
from daylily_tapdb.backup.receipts import Actor, read_receipts, write_receipt
from daylily_tapdb.backup.recovery import build_recovery_family
from daylily_tapdb.backup.source_contract import QuarantineInventory
from daylily_tapdb.sequence_fence import acl_snapshot
from daylily_tapdb.sequences import (
    SequenceProtectionError,
    acquire_database_writer_fence,
    apply_sequence_advance_plan,
    apply_writer_fence_takeover,
    build_sequence_advance_plan,
    build_writer_fence_takeover_plan,
    record_sequence_advance_outcome,
    release_database_writer_fence,
    sequence_next_value,
)
from tests.test_sequence_protection_pg import allocator as allocator_fixture
from tests.test_sequence_protection_pg import capture
from tests.test_sequence_protection_pg import control_connection as control_fixture


@pytest.fixture(name="allocator")
def owned_allocator(pg_instance):
    yield from allocator_fixture.__wrapped__(pg_instance)


@pytest.fixture(name="control_connection")
def owned_control(pg_instance):
    yield from control_fixture.__wrapped__(pg_instance)


CHILD = """
import json, os, sys
from pathlib import Path
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from daylily_tapdb.sequences import *
p = json.load(sys.stdin)
engine = create_engine(p['dsn'], poolclass=NullPool, isolation_level='REPEATABLE READ')
control = create_engine(p['control_dsn'], poolclass=NullPool, isolation_level='REPEATABLE READ')
with engine.connect() as c, control.connect() as ctl:
    with c.begin():
        inventory = capture_sequence_inventory(c, schema_name=p['target']['schema_name'], target=p['target'])
    gate = acquire_database_writer_fence(c, control_connection=ctl, inventory=inventory, receipts_dir=Path(p['journal']))
    if p['phase'] != 'acquire':
        tx = c.begin()
        plan = build_sequence_advance_plan(inventory, floors=[{'name':'objects_uid_seq','value':20,'source':'reviewed_external_reservation'}])
        apply_sequence_advance_plan(c, plan, writer_fence=gate['fence'], receipts_dir=Path(p['journal']))
        if p['phase'] == 'commit':
            tx.commit()
    os._exit(73)
"""


def kill_owner(engine, target, control_connection, directory, phase):
    payload = {
        "dsn": engine.url.render_as_string(hide_password=False),
        "control_dsn": control_connection.engine.url.render_as_string(
            hide_password=False
        ),
        "target": target,
        "journal": str(directory),
        "phase": phase,
    }
    result = subprocess.run(
        [sys.executable, "-c", CHILD],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=30,
        env=os.environ.copy(),
        check=False,
    )
    assert result.returncode == 73, result.stderr
    return next(
        item
        for item in read_receipts(directory)
        if item.detail.get("phase") == "acquire_intent"
    )


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("no_family", "A final inventory requires the reviewed recovery family"),
        ("before_apply", "Stale takeover plan"),
        ("after_replan", "Takeover journal changed while acquiring its epoch lock"),
    ],
)
def test_final_inventory_requires_the_reviewed_family_and_unchanged_journal(
    allocator, control_connection, tmp_path, monkeypatch, change, reason
):
    engine, target = allocator
    directory = tmp_path / "journal"
    directory.mkdir()
    with engine.connect() as owner, control_connection.engine.connect() as control:
        with owner.begin():
            original = capture(owner, target)
        family = None
        if change != "no_family":
            family = build_recovery_family(
                family_id=str(uuid4()),
                origin_inventory=original,
                receipts_dirs=[directory],
            )
        acquired = acquire_database_writer_fence(
            owner,
            control_connection=control,
            inventory=original,
            receipts_dir=directory,
            recovery_family=family,
        )
    reviewed = build_writer_fence_takeover_plan(
        control_connection,
        target=target,
        receipts_dir=directory,
        fence_intent_receipt_id=acquired["intent_receipt_id"],
        recovery_family=family,
    )
    final = QuarantineInventory(
        source_version="0.0.0-fixture",
        final_inventory=tmp_path / "inventory.json",
        receipt=tmp_path / "quarantine.json",
        quarantine_apply=True,
    )

    def append_evidence():
        # Advance the journal without replacing the active writer epoch.
        write_receipt(
            directory,
            operation="backup_verify",
            status="succeeded",
            actor=Actor(surface="cli"),
        )

    if change == "before_apply":
        append_evidence()
    elif change == "after_replan":

        def replan(*args, **kwargs):
            plan = build_writer_fence_takeover_plan(*args, **kwargs)
            append_evidence()
            return plan

        monkeypatch.setattr(sequence_fence, "build_writer_fence_takeover_plan", replan)

    with pytest.raises(SequenceProtectionError, match=reason):
        apply_writer_fence_takeover(
            control_connection,
            reviewed,
            receipts_dir=directory,
            target_connection_factory=lambda: pytest.fail(
                "Unexpected target connection"
            ),
            final_inventory=final,
        )
    assert not hasattr(final, "contract")
    assert not any(
        row.detail.get("phase") == "takeover_intent" for row in read_receipts(directory)
    )


def test_reconcile_original_acl_requires_an_observed_open_gate_and_stable_review(
    allocator, control_connection, tmp_path
):
    from daylily_tapdb.audit_inventory import MODE, validate_summary
    from daylily_tapdb.identity_inventory import InventoryLimits
    from daylily_tapdb.sequence_fence import (
        control_state,
        reconcile_original_acl_restoration,
        restore_acl,
    )

    engine, target = allocator
    with engine.connect() as owner, control_connection.engine.connect() as control:
        with owner.begin():
            owner.execute(
                text(f'GRANT CONNECT ON DATABASE "{target["database"]}" TO PUBLIC')
            )
            owner.execute(
                text(
                    f'CREATE TABLE "{target["schema_name"]}".audit_log ('
                    "uid bigint PRIMARY KEY, changed_by text, domain_code text, "
                    "issuer_app_code text, is_deleted boolean)"
                )
            )
            owner.execute(
                text(
                    f'INSERT INTO "{target["schema_name"]}".audit_log VALUES '
                    "(2, 'archivist', 'Z', 'daylily-tapdb', true), "
                    "(1, 'author', 'Z', 'daylily-tapdb', false)"
                )
            )
            original = capture(owner, target)
        family = build_recovery_family(
            family_id="a184b484-9263-4b93-a21f-8076c9dc9117",
            origin_inventory=original,
            receipts_dirs=[tmp_path],
        )
        acquired = acquire_database_writer_fence(
            owner,
            control_connection=control,
            inventory=original,
            receipts_dir=tmp_path,
            recovery_family=family,
        )
    # Neither session survived. Only the independently authenticated operator
    # may take over and restore the original ACL on this disposable database.
    target = dict(
        target,
        sequence_mappings=original["sequence_mappings"],
        inventory_mode=MODE,
        inventory_limits=InventoryLimits(
            max_rows=100,
            max_row_bytes=4096,
            max_receipt_bytes=1024 * 1024,
            max_audit_source_bytes=8192,
        ).as_mapping(),
    )
    plan = build_writer_fence_takeover_plan(
        control_connection,
        target=target,
        receipts_dir=tmp_path,
        fence_intent_receipt_id=acquired["intent_receipt_id"],
        recovery_family=family,
    )
    assert plan["inventory_mode"] == target["inventory_mode"]
    assert plan["inventory_limits"] == target["inventory_limits"]
    quarantine = apply_writer_fence_takeover(
        control_connection,
        plan,
        target_connection_factory=engine.connect,
        receipts_dir=tmp_path,
    )

    # This is the evidence the next operator receives after losing both sessions.
    inventory = quarantine["identity_inventory"]
    assert quarantine["inventory_mode"] == inventory["inventory_mode"] == MODE
    assert inventory["limits"] == target["inventory_limits"]
    audit = inventory["tables"]["audit_log"]
    assert audit["primary_key"] == ["uid"]
    assert "rows" not in audit
    validate_summary(
        audit, max_source_bytes=inventory["limits"]["max_audit_source_bytes"]
    )
    digest = audit["audit_digest"]
    assert digest["row_count"] == 2
    assert digest["active_count"] == digest["soft_deleted_count"] == 1
    assert quarantine["old_operation_outcome"] == "unresolved_observed_only"
    assert quarantine["origin_fence_intent_receipt_id"] == acquired["intent_receipt_id"]
    assert quarantine["recovery_family"] == family
    assert quarantine["retained_floors"] == plan["retained_floors"]
    (entry,) = (
        item
        for item in read_receipts(tmp_path)
        if item.detail.get("phase") == "quarantined"
    )
    assert entry.detail["receipt"] == quarantine

    def review(**changes):
        options = {
            "target_connection_factory": engine.connect,
            "target": target,
            "fence_intent_receipt_id": quarantine["intent_receipt_id"],
            "receipts_dir": tmp_path,
            "recovery_family": family,
            **changes,
        }
        return reconcile_original_acl_restoration(control_connection, **options)

    with pytest.raises(SequenceProtectionError, match="original database ACL"):
        review()
    with control_connection.begin():
        restore_acl(
            control_connection,
            state=control_state(control_connection, target),
            original_acl=plan["original_acl"],
        )
    with pytest.raises(
        SequenceProtectionError, match="original explicit recovery family"
    ):
        review(recovery_family=None)
    with pytest.raises(
        SequenceProtectionError, match="original explicit sequence mappings"
    ):
        review(target=original["target"])
    with pytest.raises(SequenceProtectionError, match="unchanged reviewed plan"):
        review(dry_run=False)
    with (
        control_connection.begin(),
        pytest.raises(SequenceProtectionError, match="transaction-free control"),
    ):
        review()
    with pytest.raises(SequenceProtectionError, match="target observation requires"):
        review(
            target_connection_factory=engine.execution_options(
                isolation_level="READ COMMITTED"
            ).connect
        )
    stale = review()
    with engine.begin() as connection:
        connection.execute(
            text(f'INSERT INTO "{target["schema_name"]}".objects DEFAULT VALUES')
        )
    with pytest.raises(SequenceProtectionError, match="plan changed"):
        review(dry_run=False, preflight_receipt=stale)
    current = review()
    outcome = review(dry_run=False, preflight_receipt=current)
    assert outcome["reviewed_plan_sha256"] == current["sha256"]
    assert outcome["sequence_verification"]["ok"] is True
    assert outcome["old_operation_outcome"] == "unknown"
    assert outcome["establishes_writer_fence"] is False
    with pytest.raises(SequenceProtectionError, match="latest unresolved takeover"):
        review()


@pytest.mark.parametrize("phase", ["acquire", "uncommitted", "commit"])
def test_new_process_takeover_preserves_all_floors_and_restores_exact_acl(
    allocator, control_connection, tmp_path, phase
):
    engine, target = allocator
    with engine.begin() as connection:
        connection.execute(
            text(f'GRANT CONNECT ON DATABASE "{target["database"]}" TO PUBLIC')
        )
        initial = capture(connection, target)
        original_acl = acl_snapshot(
            connection, initial["physical_target"]["database_oid"]
        )
    origin = kill_owner(engine, target, control_connection, tmp_path, phase)
    reviewed = build_writer_fence_takeover_plan(
        control_connection,
        target=target,
        receipts_dir=tmp_path,
        fence_intent_receipt_id=origin.receipt_id,
    )
    assert reviewed["observed_connections_allowed"] is False
    assert reviewed["original_acl"] == original_acl

    @contextmanager
    def target_session():
        with engine.connect() as connection:
            yield connection

    receipt = apply_writer_fence_takeover(
        control_connection,
        reviewed,
        target_connection_factory=target_session,
        receipts_dir=tmp_path,
    )
    assert receipt["phase"] == "quarantined"
    assert receipt["old_operation_outcome"] == "unresolved_observed_only"
    assert receipt["requires_new_review"] is True
    if phase != "acquire":
        assert max(floor["value"] for floor in receipt["retained_floors"]) == 23
    with engine.connect() as connection:
        with connection.begin():
            assert (
                connection.execute(
                    text(
                        "SELECT datallowconn FROM pg_database WHERE datname=current_database()"
                    )
                ).scalar_one()
                is True
            )
            acl = acl_snapshot(connection, initial["physical_target"]["database_oid"])
            assert not any(
                item["grantee"] == 0 and item["privilege_type"] == "CONNECT"
                for item in acl["entries"]
            )
            current = capture(connection, target)
            fresh = build_sequence_advance_plan(
                current, floors=receipt["retained_floors"]
            )
        acquired = acquire_database_writer_fence(
            connection,
            control_connection=control_connection,
            inventory=current,
            receipts_dir=tmp_path,
            quarantine_receipt=receipt,
        )
        with connection.begin():
            result = apply_sequence_advance_plan(
                connection, fresh, writer_fence=acquired["fence"], receipts_dir=tmp_path
            )
        committed = record_sequence_advance_outcome(
            result, receipts_dir=tmp_path, outcome="committed", actor="tapdb_operator"
        )
        released = release_database_writer_fence(
            connection,
            acquired,
            control_connection=control_connection,
            result=committed,
            receipts_dir=tmp_path,
        )
        assert released["phase"] == "released"
        with connection.begin():
            assert (
                acl_snapshot(connection, initial["physical_target"]["database_oid"])[
                    "entries"
                ]
                == original_acl["entries"]
            )
            if phase != "acquire":
                assert (
                    sequence_next_value(capture(connection, target)["sequences"][0])
                    == 26
                )
