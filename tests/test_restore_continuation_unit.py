"""Admission of an interrupted isolated import from a local receipt journal."""

import pytest

from daylily_tapdb.backup import recovery
from daylily_tapdb.backup.continuation import review_continuation
from daylily_tapdb.backup.errors import BackupVerificationError
from daylily_tapdb.backup.receipts import (
    OPERATION_RESTORE,
    STATUS_FAILED,
    Actor,
    write_receipt,
)
from daylily_tapdb.identity_inventory import seal_receipt

_AUDIT_ERROR = (
    '(psycopg2.errors.UndefinedObject) role "former_runtime" does not exist\n\n'
    "[SQL: SELECT pg_catalog.pg_has_role(%(role)s,%(writer)s,'MEMBER')]"
)
_ACTOR = Actor("cli", "operator")
_FENCE = "sequence_writer_fence"
_ADVANCE = "sequence_advance"


def _interrupted_import(
    directory,
    *,
    error=_AUDIT_ERROR,
    failed_detail=None,
    commit_phase="committed",
    commit_changes=None,
    outcome_changes=None,
):
    """Publish the import, failed ACL transaction, takeover and reconciliation."""
    target = {
        "engine_type": "aurora",
        "host": "writer.invalid",
        "port": 5432,
        "database": "restored_history",
        "schema_name": "study",
        "config_identity": str(directory / "operator.yaml"),
        "domain_code": "Z",
        "owner_repo_name": "daylily-tapdb",
    }
    physical = {"database": target["database"], "database_oid": 17001}
    family = {"family_id": "1b802c55-210c-488f-8513-fc97ac86acd1"}
    provider = {"engine_version": "18.6", "writer_endpoint": target["host"]}
    source = {
        "purpose": "fenced_source_recovery",
        "source_receipts_dir": str(directory / "origin"),
        "recovery_family": family,
    }
    evidence = {
        "recovery_source": source,
        "relocation": {"operator": "source_operator"},
        "quarantine_receipt": seal_receipt({"phase": "quarantined", "source": True}),
        "destination_operator": _ACTOR.username,
        "control_target": {"database": "postgres"},
        "provider_contract": provider,
    }

    def append(operation, phase, **detail):
        return write_receipt(
            directory,
            operation=operation,
            status=phase,
            actor=_ACTOR,
            detail={"phase": phase, **detail},
        )

    identity = {
        "schema_version": recovery.RECOVERY_VERSION,
        "operation_id": "3fcf1824-12e8-4d9c-8f1c-b797221be7db",
        "target": target,
        "recovery_family": family,
    }
    intent = append(
        recovery.OPERATION_RECOVERY,
        "intent",
        **identity,
        evidence={
            **source,
            "relocation": evidence["relocation"],
            "source_quarantine_verification": {
                "quarantine_sha256": evidence["quarantine_receipt"]["sha256"],
                "family_state": {"journal_heads": {str(directory): None}},
            },
        },
        floors=[{"name": "instance_uid", "value": 81, "source": "capture"}],
    )
    observed = dict(identity, intent_sha256=intent.checksum(), physical_target=physical)
    append(recovery.OPERATION_RECOVERY, "observed", **observed)
    append(recovery.OPERATION_RECOVERY, "observed", **observed)
    acquisition = append(_FENCE, "acquire_intent", target=target)
    fence = {
        "target": target,
        "physical_target": physical,
        "provider_evidence": {"provider_contract": provider},
        "recovery_family": family,
    }
    append(
        _FENCE,
        "acquired",
        receipt=dict(fence, intent_receipt_id=acquisition.receipt_id),
    )
    advance = append(_ADVANCE, "intent", plan={"target": target})
    append(_ADVANCE, "applied_pending_commit")
    inventory = {"target": target, "sequences": [{"name": "instance_uid", "next": 82}]}
    result = {
        "phase": "committed",
        "intent_receipt_id": advance.receipt_id,
        "recovery_family": family,
        "inventory": inventory,
        **(commit_changes or {}),
    }
    commit = append(_ADVANCE, commit_phase, result=result)
    append(recovery.OPERATION_RECOVERY, "ambiguous", **observed, error=error)
    failed = write_receipt(
        directory,
        operation=OPERATION_RESTORE,
        status=STATUS_FAILED,
        actor=_ACTOR,
        backup_id="archive",
        target_label="fixture/restore/study@postgres",
        detail={"mode": "isolated", "error": error, **(failed_detail or {})},
    )

    takeover = append(_FENCE, "takeover_intent", target=target)
    quarantine = seal_receipt(
        {
            **fence,
            "phase": "quarantined",
            "intent_receipt_id": takeover.receipt_id,
            "origin_fence_intent_receipt_id": acquisition.receipt_id,
            "operator_role": _ACTOR.username,
            "source_receipts_dir": str(directory),
            "control_database": "postgres",
            "sequence_inventory": inventory,
        }
    )
    append(_FENCE, "quarantined", receipt=quarantine)
    append(recovery.OPERATION_RECOVERY, "observed", **observed)
    outcome = {
        "phase": "reconciled_observed",
        "quarantine_verification": {"quarantine_sha256": quarantine["sha256"]},
        **(outcome_changes or {}),
    }
    append(recovery.OPERATION_RECOVERY, **observed, **outcome)
    request = {
        "directory": directory,
        "target": target,
        "target_label": failed.target_label,
        "backup_id": failed.backup_id,
        "receipt_id": failed.receipt_id,
        "quarantine": quarantine,
        "evidence": evidence,
    }
    return request, intent, commit


@pytest.mark.parametrize("driver", ["psycopg", "psycopg2"])
def test_admits_only_the_original_import_and_retains_floors(tmp_path, driver):
    request, intent, commit = _interrupted_import(
        tmp_path, error=_AUDIT_ERROR.replace("psycopg2", driver)
    )
    state, link = review_continuation(**request)
    assert state == {
        "pending": {},
        "floors": intent.detail["floors"],
        "inventories": [request["quarantine"]["sequence_inventory"]],
    }
    assert link == {
        "failed_restore_receipt_id": request["receipt_id"],
        "prior_operation_id": intent.detail["operation_id"],
        "sequence_commit_receipt_id": commit.receipt_id,
        "original_family_heads": {str(tmp_path): None},
        "committed": commit.detail["result"],
        "destination_quarantine_receipt": request["quarantine"],
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"failed_detail": {"mode": "in-place"}},
        {"failed_detail": {"error": _AUDIT_ERROR.replace("former_runtime", "other")}},
        {"error": None},
        {"error": _AUDIT_ERROR.replace("pg_has_role", "other_query")},
        {"error": _AUDIT_ERROR.replace("UndefinedObject", "InsufficientPrivilege")},
    ],
)
def test_rejects_other_failures_even_after_commit(tmp_path, changes):
    request, _, _ = _interrupted_import(tmp_path, **changes)
    with pytest.raises(BackupVerificationError, match="failed isolated audit role"):
        review_continuation(**request)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"receipt_id": "absent"}, "Missing failed restore"),
        ({"backup_id": "another-archive"}, "failed isolated audit role"),
        ({"target_label": "another-target"}, "failed isolated audit role"),
    ],
)
def test_requires_the_exact_failed_restore(tmp_path, changes, reason):
    request, _, _ = _interrupted_import(tmp_path)
    with pytest.raises(BackupVerificationError, match=reason):
        review_continuation(**(request | changes))


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"commit_phase": "applied_pending_commit"}, "Missing committed isolated"),
        ({"commit_changes": {"phase": "aborted"}}, "Destination allocator"),
        ({"commit_changes": {"intent_receipt_id": "other"}}, "Destination allocator"),
        ({"commit_changes": {"recovery_family": {}}}, "Destination allocator"),
        ({"commit_changes": {"inventory": {}}}, "Destination allocator"),
        ({"outcome_changes": {"phase": "reconciled"}}, "reconciled observation"),
        (
            {
                "outcome_changes": {
                    "quarantine_verification": {"quarantine_sha256": "other"}
                }
            },
            "reconciled observation",
        ),
    ],
)
def test_rejects_incomplete_or_unrelated_outcomes(tmp_path, changes, reason):
    request, _, _ = _interrupted_import(tmp_path, **changes)
    with pytest.raises(BackupVerificationError, match=reason):
        review_continuation(**request)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("recovery_source", {"recovery_family": {"family_id": "other"}}),
        ("relocation", {"operator": "other"}),
        ("quarantine_receipt", {"sha256": "other"}),
    ],
)
def test_rejects_changed_source_evidence(tmp_path, field, value):
    request, _, _ = _interrupted_import(tmp_path)
    request["evidence"][field].update(value)
    with pytest.raises(
        BackupVerificationError, match="original source, target and family"
    ):
        review_continuation(**request)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("operator_role", "other"),
        ("origin_fence_intent_receipt_id", "other"),
        ("physical_target", {"database_oid": 17002}),
        ("provider_evidence", {"provider_contract": {}}),
        ("sha256", "unrecorded"),
    ],
)
def test_requires_the_recorded_destination_takeover(tmp_path, field, value):
    request, _, _ = _interrupted_import(tmp_path)
    request["quarantine"][field] = value
    with pytest.raises(BackupVerificationError, match="current takeover receipt"):
        review_continuation(**request)


@pytest.mark.parametrize(
    ("operation", "phase", "reason"),
    [
        (_FENCE, "release_intent", "current takeover receipt"),
        (_ADVANCE, "intent", "Destination allocator"),
    ],
)
def test_rejects_superseding_activity(tmp_path, operation, phase, reason):
    request, _, _ = _interrupted_import(tmp_path)
    write_receipt(
        tmp_path,
        operation=operation,
        status=phase,
        actor=_ACTOR,
        detail={"phase": phase, "target": request["target"]},
    )
    with pytest.raises(BackupVerificationError, match=reason):
        review_continuation(**request)
