"""Offline decision traces using the existing private-registry fixture. No issuance."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest
from meridian_euid import EUIDGovernanceError

from daylily_tapdb.grants import (
    GrantDecision,
    SuccessorTransfer,
    bind_successor,
    grant_status,
    writer_grant_receipt,
)
from daylily_tapdb.issuance import profile_from_config
from daylily_tapdb.issuance_lifecycle import _governance
from daylily_tapdb.security_context import Attribution


@pytest.fixture
def writer(versioned_issuance_config, tmp_path):
    cfg = {
        **versioned_issuance_config,
        "user": "runtime",
        "engine_type": "local",
        "host": "localhost",
        "port": 5432,
        "database": "destination",
        "config_path": str(tmp_path / "writer.yaml"),
    }
    target = {
        key: cfg[key]
        for key in (
            "host",
            "database",
            "schema_name",
            "engine_type",
            "port",
            "domain_code",
            "owner_repo_name",
        )
    }
    policy = cfg["issuance_profile"]
    decision = {
        "site": policy["site"],
        "app": policy["role_prefixes"]["template"],
        "allocator_id": "template-sequence",
        "wire_version": policy["spec_version"],
        "holder": "local-holder",
        "grant_source": "private",
        "registry_revision": policy["registry_revision"],
        "holder_policy_revision": "initial-policy",
        "decision_id": "initial-delegation",
        "action": "delegate",
        "writer": {
            **target,
            "config_identity": cfg["config_path"],
            "deployment_id": "destination",
            "deployment_environment": "development",
        },
    }
    bind = {
        "format": "tapdb-runtime-principal/v1",
        "operation": "bind",
        "status": "applied",
        "target": {
            **target,
            "issuance_profile": policy,
            "config_path": cfg["config_path"],
            "user": cfg["user"],
        },
        "sha256": "bind-reference",
        "applied_at": "2026-01-01T00:00:00+00:00",
    }
    return cfg, decision, bind


def _record(cfg, decision, *, result=None, restore=None):
    return writer_grant_receipt(
        cfg,
        decision=GrantDecision.model_validate(decision),
        attribution=Attribution(
            actor_kind="human",
            actor_issuer="fixture",
            actor_subject="operator",
            service_identity="operator",
            request_id="record",
            operation_id="writer-grant",
        ),
        stage="applied" if result is not None else "acknowledged",
        native_result=result,
        restore_result=restore,
    )


def test_disconnection_and_suspension_do_not_rewrite_last_receipt(writer):
    cfg, decision, bind = writer
    active = _record(cfg, decision, result=bind)
    change = {
        **decision,
        "action": "suspend",
        "decision_id": "stop-issuing",
        "holder_policy_revision": "halt",
        "registry_revision": "suspended",
    }
    request = GrantDecision.model_validate(change)
    offline = grant_status(request, reachability="unreachable", last_applied=active)
    assert offline["delivery"] == "pending"
    assert offline["enforcement"] == "unknown"
    assert offline["last_local_state"] == "permitted"
    assert offline["last_applied"]["registry_revision"] == decision["registry_revision"]
    assert offline["requested"]["registry_revision"] == "suspended"
    assert cfg["config_path"] not in json.dumps(offline)
    ack = _record(None, change)
    pending = grant_status(
        request, reachability="reachable", acknowledgement=ack, last_applied=active
    )
    assert pending["delivery"] == "acknowledged"
    assert pending["enforcement"] == "permitted"
    with pytest.raises(ValueError, match="closure or quarantine"):
        _record(None, change, result=bind)
    stopped = _record(
        None,
        change,
        result={
            "schema_version": "tapdb-writer-relocation-handoff/v1",
            "phase": "closed_for_relocation",
            "target": request.writer.target(),
            "sha256": "close-reference",
            "intent_receipt_id": "closure-intent",
            "source_receipts_dir": "/source-journal",
        },
    )
    reported = grant_status(request, reachability="reachable", last_applied=stopped)
    assert reported["delivery"] == "applied"
    assert reported["enforcement"] == "stopped"
    assert (
        grant_status(request, reachability="unreachable", last_applied=stopped)[
            "enforcement"
        ]
        == "unknown"
    )


@pytest.mark.parametrize("action", ["reserve", "dispute"])
def test_non_issuing_holder_decisions(writer, action):
    cfg, decision, bind = writer
    with pytest.raises(ValueError, match="no issuance authority"):
        _record(cfg, {**decision, "action": action}, result=bind)


def test_exact_private_grant_and_receipt_scope(writer):
    cfg, decision, bind = writer
    policy = _governance(cfg, profile_from_config(cfg))["issuance_policy"]
    assert policy["wire_version"] == decision["wire_version"]
    assert policy["library_version"] != policy["wire_version"]
    applied = _record(cfg, decision, result=bind)
    assert "approval_tokens" not in json.dumps(applied)
    changed = GrantDecision.model_validate({**decision, "allocator_id": "other"})
    with pytest.raises(ValueError, match="another grant scope"):
        grant_status(changed, reachability="reachable", last_applied=applied)
    with pytest.raises(ValueError, match="reader binding"):
        _record(cfg, decision, result={**bind, "read_only": True})
    with pytest.raises(ValueError, match="provisioned profile"):
        _record(cfg, {**decision, "registry_revision": "other"}, result=bind)
    with pytest.raises(ValueError, match="deployment"):
        _record(
            cfg, decision, result={**bind, "target": {**bind["target"], "port": 5111}}
        )
    path = Path(cfg["prefix_ownership_registry_path"])
    path.write_text(json.dumps({"version": "1", "ownership": {decision["site"]: {}}}))
    with pytest.raises(EUIDGovernanceError):
        _record(cfg, decision, result=bind)


@pytest.fixture
def replacement(writer):
    cfg, decision, bind = writer
    change = {
        **decision,
        "action": "transfer",
        "decision_id": "move-writer",
        "predecessor": {
            **decision["writer"],
            "deployment_id": "source",
            "database": "source",
            "config_identity": "/source-config",
        },
    }
    request = GrantDecision.model_validate(change)
    apps = sorted(profile_from_config(cfg).role_prefixes.prefixes())
    decisions = [
        GrantDecision.model_validate(
            {
                **change,
                "app": app,
                "decision_id": f"transfer.{app}",
                "allocator_id": f"allocator.{app}",
            }
        )
        for app in apps
    ]
    source = request.predecessor.target()
    family = {"family_id": "one-family"}
    inventory = {
        "target": source,
        "physical_target": {"database_oid": 100},
        "sequences": [
            {
                "name": f"sequence_{app}",
                "mapping": {"kind": "prefix", "prefix": app},
            }
            for app in apps
        ],
    }
    quarantine = {
        **inventory,
        "schema_version": "tapdb-writer-fence-takeover/v1",
        "phase": "quarantined",
        "intent_receipt_id": "source-intent",
        "source_receipts_dir": "/source-journal",
        "recovery_family": family,
        "sha256": "source-quarantine",
    }
    recovery = {
        "source_state_sha256": "retained-source-floors",
        "family_state_sha256": "retained-reservations",
        "destination": request.writer.target(),
        "destination_receipts_dir": "/destination-journal",
        "quarantine_receipt": quarantine,
        "recovery_source": {
            "purpose": "fenced_source_recovery",
            "source_receipts_dir": "/source-journal",
            "recovery_family": family,
            "source_contract": {
                "sequence_inventory": inventory,
                "recovery_family": family,
                "sha256": "final-contract",
            },
        },
    }
    restore = {
        "target_database": cfg["database"],
        "target_schema": cfg["schema_name"],
        "ok": True,
        "principal_binding_required": True,
        "dry_run": False,
        "historical_copy": False,
        "quarantined": False,
        "receipt_id": "restore-receipt",
        "plan": {"recovery": recovery},
    }
    return cfg, decisions, bind, restore


def test_successor_requires_native_recovery_and_writable_binding(
    replacement, monkeypatch, tmp_path
):
    cfg, decisions, bind, restore = replacement
    request = decisions[0]
    assert (
        grant_status(request, reachability="reachable", restore_result=restore)[
            "last_local_state"
        ]
        == "restored_non_issuing"
    )
    calls = []

    def native_bind(config, *, successor_transfer, **kwargs):
        calls.append((config, kwargs))
        return {
            **bind,
            "plan_sha256": "reviewed-transfer",
            "successor_transfer": successor_transfer.for_config(config),
        }

    monkeypatch.setattr(
        "daylily_tapdb.runtime_principal.bind_runtime_principal", native_bind
    )
    receipt = tmp_path / "bind-plan.json"
    with pytest.raises(ValueError, match="requires completed"):
        _record(cfg, request, result=bind)
    with pytest.raises(ValueError, match="copy or rehearsal"):
        _record(cfg, request, result=bind, restore={**restore, "historical_copy": True})
    with pytest.raises(ValueError, match="full restore result"):
        bind_successor(
            cfg,
            decisions=decisions,
            restore_result={**restore, "plan": None},
            receipt_path=receipt,
            apply=True,
        )
    for missing in ("quarantine_receipt", "source_state_sha256", "family_state_sha256"):
        incomplete = deepcopy(restore)
        incomplete["plan"]["recovery"][missing] = None
        with pytest.raises(ValueError, match="predecessor"):
            bind_successor(
                cfg,
                decisions=decisions,
                restore_result=incomplete,
                receipt_path=receipt,
                apply=True,
            )
    unassigned = deepcopy(restore)
    contract = unassigned["plan"]["recovery"]["recovery_source"]["source_contract"]
    contract["sequence_inventory"]["sequences"].pop()
    with pytest.raises(ValueError, match="original allocator"):
        bind_successor(
            cfg,
            decisions=decisions,
            restore_result=unassigned,
            receipt_path=receipt,
            apply=True,
        )
    assert not calls
    result = bind_successor(
        cfg,
        decisions=decisions[::-1],
        restore_result=restore,
        receipt_path=receipt,
        apply=True,
    )
    assert calls == [
        (cfg, {"receipt_path": receipt, "apply": True, "preview_only": False})
    ]
    payload = result["successor_transfer"]
    assert payload["apps"] == sorted(item.app for item in decisions)
    assert payload["source_sequences"] == {
        item.app: f"sequence_{item.app}" for item in decisions
    }
    for item in decisions:
        chosen = payload["decisions"][item.app]
        assert chosen == item.model_dump(exclude_none=True)
        transferred = _record(cfg, item, result=result, restore=restore)
        evidence = transferred["evidence"]
        assert evidence["recovery_family_id"] == "one-family"
        assert evidence["source_sequence"] == f"sequence_{item.app}"
        assert evidence["native_plan_sha256"] == result["plan_sha256"]
        assert evidence["applied_decision_id"] == item.decision_id
        status = grant_status(
            item,
            reachability="reachable",
            restore_result=restore,
            last_applied=transferred,
        )
        assert status["enforcement"] == "permitted"
        assert cfg["config_path"] not in json.dumps(status)


def test_successor_cli_submits_one_complete_transfer(
    replacement, monkeypatch, tmp_path
):
    from typer.testing import CliRunner

    from daylily_tapdb.cli import issuance

    cfg, decisions, _, restore = replacement
    source = tmp_path / "restore.json"
    source.write_text(json.dumps(restore))
    receipt = tmp_path / "bind-plan.json"
    args = [
        "bind-successor",
        "--restore-result",
        str(source),
        "--receipt",
        str(receipt),
    ]
    for decision in decisions:
        path = tmp_path / f"{decision.app}.json"
        path.write_text(decision.model_dump_json())
        args.extend(["--decision", str(path)])
    calls = []

    def bind(config, **kwargs):
        calls.append((config, kwargs))
        return {"status": "planned"}

    monkeypatch.setattr(issuance, "get_db_config", lambda: cfg)
    monkeypatch.setattr(issuance, "dry_run_requested", lambda: False)
    monkeypatch.setattr(issuance, "bind_successor", bind)
    monkeypatch.setattr(issuance, "preview_or_emit", lambda result: result)
    result = CliRunner().invoke(issuance.issuance_app, args)
    assert result.exit_code == 0, result.output
    assert calls == [
        (
            cfg,
            {
                "decisions": decisions,
                "restore_result": restore,
                "receipt_path": receipt,
                "apply": False,
                "preview_only": False,
            },
        )
    ]


def test_successor_cannot_open_extra_apps_or_combine_sources(replacement):
    cfg, decisions, _, restore = replacement
    first, second, *others = decisions
    with pytest.raises(ValueError, match="every writable APP"):
        SuccessorTransfer(cfg, decisions=[first], restore_result=restore)
    with pytest.raises(ValueError, match="every writable APP"):
        duplicate = second.model_copy(update={"app": first.app})
        SuccessorTransfer(
            cfg, decisions=[first, duplicate, *others], restore_result=restore
        )
    with pytest.raises(ValueError, match="decision ID"):
        duplicate = second.model_copy(update={"decision_id": first.decision_id})
        SuccessorTransfer(
            cfg, decisions=[first, duplicate, *others], restore_result=restore
        )
    with pytest.raises(ValueError, match="predecessor and successor"):
        other = second.model_copy(
            update={
                "predecessor": second.predecessor.model_copy(
                    update={"database": "another"}
                )
            }
        )
        SuccessorTransfer(
            cfg, decisions=[first, other, *others], restore_result=restore
        )
    with pytest.raises(ValueError, match="provisioned profile"):
        other = second.model_copy(update={"registry_revision": "another"})
        SuccessorTransfer(
            cfg, decisions=[first, other, *others], restore_result=restore
        )
    with pytest.raises(ValueError, match="writable transfers"):
        other = second.model_copy(update={"action": "suspend", "predecessor": None})
        SuccessorTransfer(
            cfg, decisions=[first, other, *others], restore_result=restore
        )
    with pytest.raises(ValueError, match="version 2"):
        SuccessorTransfer(
            {**cfg, "issuance_profile": {"version": 1, "mode": "canonical"}},
            decisions=decisions,
            restore_result=restore,
        )


def test_successor_cannot_relabel_a_native_bind_or_restore(replacement):
    cfg, decisions, bind, restore = replacement
    transfer = SuccessorTransfer(cfg, decisions=decisions, restore_result=restore)
    item = decisions[-1]
    payload = transfer.for_config(cfg)
    result = {**bind, "plan_sha256": "reviewed-transfer", "successor_transfer": payload}
    with pytest.raises(ValueError, match="runtime principal"):
        transfer.for_config({**cfg, "user": "different"})
    with pytest.raises(ValueError, match="exact transfer"):
        _record(cfg, item, result=bind, restore=restore)
    with pytest.raises(ValueError, match="exact transfer"):
        _record(cfg, item, result=result, restore={**restore, "receipt_id": "another"})
    with pytest.raises(ValueError, match="only record"):
        delegated = item.model_copy(update={"action": "delegate", "predecessor": None})
        _record(cfg, delegated, result=result)
    for field in ("decision_id", "allocator_id", "holder_policy_revision"):
        with pytest.raises(ValueError, match="exact transfer"):
            other = item.model_copy(update={field: "another"})
            _record(cfg, other, result=result, restore=restore)
    payload["apps"].pop()
    with pytest.raises(ValueError, match="exact transfer"):
        _record(cfg, item, result=result, restore=restore)
    assert transfer.for_config(cfg)["apps"] == sorted(d.app for d in decisions)
