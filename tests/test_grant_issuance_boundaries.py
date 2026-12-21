"""Offline checks on holder decisions, native evidence and CLI reporting."""

import json
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from daylily_tapdb.cli import issuance
from daylily_tapdb.grants import (
    GrantDecision,
    SuccessorTransfer,
    grant_status,
    writer_grant_receipt,
)
from daylily_tapdb.security_context import Attribution
from tests.test_grant_lifecycle import _record
from tests.test_grant_lifecycle import replacement as replacement
from tests.test_grant_lifecycle import writer as writer


@pytest.mark.parametrize(
    "change, error",
    [
        ({"holder": " holder"}, "exact nonempty"),
        ({"grant_source": "public"}, "private grant"),
        ({"action": "transfer"}, "explicit predecessor"),
    ],
)
def test_invalid_decision(writer, change, error):
    _, decision, _ = writer
    with pytest.raises(ValueError, match=error):
        GrantDecision.model_validate({**decision, **change})


def test_relabeling_the_same_target_is_not_a_transfer(writer):
    _, decision, _ = writer
    predecessor = {**decision["writer"], "deployment_id": "M-old"}
    with pytest.raises(ValueError, match="distinct successor"):
        GrantDecision.model_validate(
            {**decision, "action": "transfer", "predecessor": predecessor}
        )


def test_transfer_requires_unique_allocators_and_explicit_destination(replacement):
    cfg, decisions, _, restore = replacement
    recovery = restore["plan"]["recovery"]
    contract = recovery["recovery_source"]["source_contract"]
    sequences = contract["sequence_inventory"]["sequences"]
    sequences.append(sequences[0])
    with pytest.raises(ValueError, match="one original allocator"):
        SuccessorTransfer(cfg, decisions=decisions, restore_result=restore)
    sequences.pop()
    recovery.pop("destination")
    with pytest.raises(ValueError, match="explicit recovery destination"):
        SuccessorTransfer(cfg, decisions=decisions, restore_result=restore)


def test_transfer_mapping_detaches_evidence(replacement):
    cfg, decisions, _, restore = replacement
    transfer = SuccessorTransfer(cfg, decisions=decisions, restore_result=restore)
    snapshot = dict(transfer)
    assert len(transfer) == len(snapshot)
    assert snapshot == transfer.for_config(cfg)
    snapshot["decisions"].clear()
    assert set(transfer["decisions"]) == {item.app for item in decisions}


@pytest.mark.parametrize(
    "change, error",
    [
        ({"status": "planned"}, "applied operator result"),
        ({"operation": "unknown"}, "writer bind"),
        ({"successor_transfer": {}}, "only record its transfer"),
    ],
)
def test_invalid_native_application(writer, change, error):
    cfg, decision, bind = writer
    with pytest.raises(ValueError, match=error):
        _record(cfg, decision, result={**bind, **change})


def test_transition_requires_exact_profile_and_runtime_principal(writer):
    cfg, decision, bind = writer
    transition = {
        **bind,
        "format": "tapdb-issuance-transition/v1",
        "operation": "role-prefix-transition",
        "new_profile": cfg["issuance_profile"],
    }
    recorded = _record(cfg, decision, result=transition)
    assert recorded["evidence"]["operation"] == "role-prefix-transition"
    with pytest.raises(ValueError, match="Applied profile differs"):
        _record(cfg, decision, result={**transition, "new_profile": {}})
    other = {**bind["target"], "user": "another-user"}
    with pytest.raises(ValueError, match="another runtime principal"):
        _record(cfg, decision, result={**transition, "target": other})


@pytest.fixture
def actor():
    return Attribution(
        actor_kind="human",
        actor_issuer="fixture",
        actor_subject="operator",
        service_identity="operator",
        request_id="M-request",
        operation_id="M-operation",
    )


def test_stage_requires_matching_evidence(writer, actor):
    _, raw, bind = writer
    decision = GrantDecision.model_validate(raw)
    with pytest.raises(ValueError, match="operator attribution"):
        writer_grant_receipt(
            None, decision=decision, attribution=None, stage="acknowledged"
        )
    with pytest.raises(ValueError, match="does not apply"):
        writer_grant_receipt(
            None,
            decision=decision,
            attribution=actor,
            stage="acknowledged",
            native_result=bind,
        )
    with pytest.raises(ValueError, match="requires the native"):
        writer_grant_receipt(
            None, decision=decision, attribution=actor, stage="applied"
        )
    with pytest.raises(ValueError, match="writable deployment"):
        _record(None, raw, result=bind)


def test_acknowledgement_identity_and_reachability(writer):
    _, raw, _ = writer
    decision = GrantDecision.model_validate(raw)
    with pytest.raises(ValueError, match="reachability"):
        grant_status(decision, reachability="unknown")
    for change, error in [
        ({"decision_id": "M-other"}, "different decision"),
        ({"action": "retire"}, "Conflicting records"),
    ]:
        ack = _record(None, {**raw, **change})
        with pytest.raises(ValueError, match=error):
            grant_status(decision, reachability="reachable", acknowledgement=ack)


def test_status_rejects_incomplete_or_unrelated_evidence(writer):
    cfg, raw, bind = writer
    decision = GrantDecision.model_validate(raw)
    applied = _record(cfg, raw, result=bind)
    for change, error in [
        ({"attribution": None}, "applied writer grant receipt"),
        ({"evidence": {}}, "native writer result"),
        (
            {"evidence": {**applied["evidence"], "operation": "quarantined"}},
            "native grant application",
        ),
    ]:
        with pytest.raises(ValueError, match=error):
            grant_status(
                decision, reachability="reachable", last_applied={**applied, **change}
            )


def test_restore_cannot_inherit_local_authority(writer, replacement):
    cfg, raw, bind = writer
    _, _, _, restore = replacement
    decision = GrantDecision.model_validate(raw)
    with pytest.raises(ValueError, match="explicit transfer"):
        _record(cfg, raw, result=bind, restore=restore)
    with pytest.raises(ValueError, match="successful restore"):
        grant_status(
            decision, reachability="reachable", restore_result={**restore, "ok": False}
        )
    with pytest.raises(ValueError, match="cannot inherit"):
        grant_status(
            decision,
            reachability="reachable",
            last_applied=_record(cfg, raw, result=bind),
            restore_result=restore,
        )


def test_cli_acknowledgement_preview_and_status(writer, actor, monkeypatch, tmp_path):
    _, raw, _ = writer
    source = tmp_path / "decision.json"
    source.write_text(json.dumps(raw))
    target = tmp_path / "ack.json"
    emit = Mock()
    write = Mock()
    monkeypatch.setattr(issuance, "invocation_attribution", lambda: actor)
    monkeypatch.setattr(
        issuance, "get_db_config", lambda: pytest.fail("unexpected config lookup")
    )
    monkeypatch.setattr(issuance, "emit_document", emit)
    monkeypatch.setattr(issuance, "_write_receipt", write)
    monkeypatch.setattr(issuance, "dry_run_requested", lambda: True)
    preview = issuance.record_grant(source, "acknowledged", target, None, None)
    assert preview == {
        "status": "planned",
        "stage": "acknowledged",
        "receipt": str(target),
    }
    write.assert_not_called()
    emit.assert_not_called()
    monkeypatch.setattr(issuance, "dry_run_requested", lambda: False)
    issuance.record_grant(source, "acknowledged", target, None, None)
    write.assert_called_once()
    assert write.call_args.args[0] == target
    emit.assert_called_once_with({"stage": "acknowledged", "receipt": str(target)})
    target.write_text(json.dumps(write.call_args.args[1]))
    issuance.describe_grant(source, "unreachable", target, None, None)
    status = emit.call_args.args[0]
    assert status["delivery"] == "acknowledged"
    assert status["enforcement"] == "unknown"
    assert raw["writer"]["config_identity"] not in json.dumps(status)


@pytest.mark.parametrize(
    "command, options",
    [
        ("grant-record", ["--stage", "acknowledged", "--receipt", "/unused"]),
        ("grant-status", ["--reachability", "reachable"]),
        ("bind-successor", ["--restore-result", "/unused", "--receipt", "/unused"]),
    ],
)
def test_cli_rejects_relative_evidence(command, options, monkeypatch):
    error = Mock()
    monkeypatch.setattr(issuance.ccyo_out, "emit_error_json", error)
    monkeypatch.setattr(issuance, "get_db_config", lambda: {})
    result = CliRunner().invoke(
        issuance.issuance_app, [command, "--decision", "relative.json", *options]
    )
    assert result.exit_code == 2
    error.assert_called_once()
    code, message = error.call_args.args
    assert code == "issuance_grant_error"
    assert "absolute files" in message
