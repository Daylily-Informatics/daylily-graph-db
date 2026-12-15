"""Journal admission for a PG16 relocation interrupted at audit ACL installation."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping

from daylily_tapdb.backup import recovery
from daylily_tapdb.backup.errors import BackupVerificationError
from daylily_tapdb.backup.receipts import OPERATION_RESTORE, STATUS_FAILED, Receipt
from daylily_tapdb.identity_inventory import validate_target
from daylily_tapdb.sequence_fence import active_epoch

# This older release recorded a database exception, without a stage identifier.
# Accept only the missing-role error on the audit membership query after commit.
_MISSING_AUDIT_ROLE = re.compile(
    r'^\(psycopg2?\.errors\.UndefinedObject\) role "[^"\n]+" does not exist\n+'
    r"\[SQL: SELECT pg_catalog\.pg_has_role\(%\(role\)s,%\(writer\)s,'MEMBER'\)\]"
)


def _failed_restore(
    history: list[Receipt], receipt_id: str, backup_id: str, label: str
) -> int:
    index = next(
        (i for i, item in enumerate(history) if item.receipt_id == receipt_id), -1
    )
    if index < 9:
        raise BackupVerificationError(
            "Missing failed restore or its original import history"
        )
    failed = history[index]
    error = failed.detail.get("error")
    if (
        failed.operation != OPERATION_RESTORE
        or failed.status != STATUS_FAILED
        or failed.backup_id != backup_id
        or failed.target_label != label
        or failed.detail.get("mode") != "isolated"
        or not isinstance(error, str)
        or not _MISSING_AUDIT_ROLE.match(error)
        or history[index - 1].detail.get("error") != error
    ):
        raise BackupVerificationError(
            "Continuation requires the failed isolated audit role lookup"
        )
    return index


def review_continuation(
    directory: Path,
    *,
    target: Mapping[str, Any],
    target_label: str,
    backup_id: str,
    receipt_id: str,
    quarantine: Mapping[str, Any],
    evidence: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read the admitted operation and retained floors from a single native snapshot."""
    history = recovery._history(directory)
    target = validate_target(target, str(target["schema_name"]))
    state = recovery._retained_state(history, target=target, require_terminal=True)
    i = _failed_restore(history, receipt_id, backup_id, target_label)
    # The isolated executor writes this contiguous segment from intent to failure.
    # The observed pair brackets pg_restore. The final transaction rolled back.
    segment = history[i - 9 : i]
    if [(item.operation, item.detail.get("phase")) for item in segment] != [
        (recovery.OPERATION_RECOVERY, "intent"),
        (recovery.OPERATION_RECOVERY, "observed"),
        (recovery.OPERATION_RECOVERY, "observed"),
        ("sequence_writer_fence", "acquire_intent"),
        ("sequence_writer_fence", "acquired"),
        ("sequence_advance", "intent"),
        ("sequence_advance", "applied_pending_commit"),
        ("sequence_advance", "committed"),
        (recovery.OPERATION_RECOVERY, "ambiguous"),
    ]:
        raise BackupVerificationError(
            "Missing committed isolated import before audit failure"
        )
    intent, before, after, acquisition, acquired, advance, _, commit, failure = segment
    operation_id = intent.detail["operation_id"]
    prior = intent.detail["evidence"]
    source = evidence["recovery_source"]
    family = source["recovery_family"]
    if (
        any(
            row.detail.get("target") != target
            or row.detail.get("operation_id") != operation_id
            for row in (intent, before, after, failure)
        )
        or intent.detail.get("recovery_family") != family
        or prior.get("relocation") != evidence["relocation"]
        or any(prior.get(key) != value for key, value in source.items())
        or prior.get("source_quarantine_verification", {}).get("quarantine_sha256")
        != evidence["quarantine_receipt"].get("sha256")
    ):
        raise BackupVerificationError(
            "Continuation must retain the original source, target and family"
        )

    original = acquired.detail["receipt"]
    committed = commit.detail["result"]
    epoch = active_epoch(history, target)
    if (
        epoch is None
        or epoch.detail["phase"] != "takeover_intent"
        or quarantine.get("phase") != "quarantined"
        or quarantine.get("intent_receipt_id") != epoch.receipt_id
        or quarantine.get("origin_fence_intent_receipt_id") != acquisition.receipt_id
        or original["intent_receipt_id"] != acquisition.receipt_id
        or original["target"] != target
        or quarantine.get("target") != target
        or quarantine.get("physical_target") != original["physical_target"]
        or quarantine.get("operator_role") != evidence["destination_operator"]
        or quarantine.get("source_receipts_dir") != str(directory)
        or quarantine.get("control_database") != evidence["control_target"]["database"]
        or quarantine.get("recovery_family") != family
        or original["provider_evidence"]["provider_contract"]
        != evidence["provider_contract"]
        or quarantine.get("provider_evidence", {}).get("provider_contract")
        != evidence["provider_contract"]
        or not any(
            row.operation == "sequence_writer_fence"
            and row.detail.get("phase") == "quarantined"
            and row.detail.get("receipt") == quarantine
            for row in history[i + 1 :]
        )
    ):
        raise BackupVerificationError(
            "Continuation requires the original destination's current takeover receipt"
        )
    if (
        committed["phase"] != "committed"
        or committed["intent_receipt_id"] != advance.receipt_id
        or committed.get("recovery_family") != family
        or committed["inventory"] != quarantine.get("sequence_inventory")
        or any(row.operation == "sequence_advance" for row in history[i + 1 :])
    ):
        raise BackupVerificationError(
            "Destination allocator differs from the committed restore"
        )
    outcomes = [
        row.detail
        for row in history[i + 1 :]
        if row.operation == recovery.OPERATION_RECOVERY
        and row.detail.get("target") == target
    ]
    if (
        not outcomes
        or outcomes[-1]["phase"] != "reconciled_observed"
        or outcomes[-1]["operation_id"] != operation_id
        or outcomes[-1]["quarantine_verification"]["quarantine_sha256"]
        != quarantine["sha256"]
    ):
        raise BackupVerificationError(
            "Destination recovery needs its matching reconciled observation"
        )
    return state, {
        "failed_restore_receipt_id": receipt_id,
        "prior_operation_id": operation_id,
        "sequence_commit_receipt_id": commit.receipt_id,
        "original_family_heads": prior["source_quarantine_verification"][
            "family_state"
        ]["journal_heads"],
        "committed": committed,
        "destination_quarantine_receipt": dict(quarantine),
    }
