"""Receipt-bound in-place recognition, using local operator fixtures only."""

import json
from contextlib import nullcontext
from dataclasses import asdict, replace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest

from daylily_tapdb.issuance import profile_from_config
from daylily_tapdb.migration19 import (
    AppliedIssuerTransition,
    Endpoint,
    Migration,
    RecoveryError,
    adopt,
    journal,
    postgres,
)
from daylily_tapdb.migration19.recognition import _same_host
from daylily_tapdb.runtime_principal import _seal
from daylily_tapdb.security_context import Attribution
from tests.test_migration_run import recovery as recovery
from tests.test_runtime_principal import cfg as cfg


@pytest.mark.parametrize(
    "pin,address,allowed",
    [
        ("192.0.2.5", "192.0.2.5", True),
        ("192.0.2.5", "192.0.2.5/32", True),
        ("192.0.2.5", "192.0.2.5/24", False),
        ("192.0.2.6", "192.0.2.5/32", False),
        ("2001:db8::5", "2001:db8::5/128", True),
        ("2001:db8::5", "2001:db8::5/64", False),
        ("2001:db8::6", "2001:db8::5/128", False),
        ("192.0.2.5", "invalid", False),
    ],
)
def test_maintenance_pin_matches_only_one_physical_host(pin, address, allowed):
    assert _same_host(pin, address) is allowed


@pytest.fixture
def recognition(cfg, versioned_issuance_config, recovery, tmp_path, monkeypatch):
    _, family, handoff = recovery
    old = profile_from_config(versioned_issuance_config).to_dict()
    new = {**old, "registry_revision": "next-reviewed-revision"}
    config = {
        **cfg,
        **versioned_issuance_config,
        "engine_type": "aurora",
        "host": "writer.example.org",
        "hostaddr": "192.0.2.5",
        "region": "us-west-2",
        "cluster_identifier": "example",
        "sslrootcert": str(tmp_path / "ca.pem"),
        "issuance_profile": new,
    }
    endpoint = Endpoint(
        config, {**config, "database": "control"}, {"engine": "aurora"}, None, {}
    )
    actor = Attribution(
        "human", "operator", "owner", "migration", str(uuid4()), str(uuid4())
    )
    physical = {
        "database_oid": 101,
        "database": config["database"],
        "server_address": "192.0.2.5/32",
        "server_port": config["port"],
    }
    member = {"target": endpoint.target(), "physical_target": physical}
    path = tmp_path / "adopted.sqlite"
    adopt(
        path,
        {**handoff, "member": member, "members": [member], "issuer": old},
        actor="owner",
    )
    selection = AppliedIssuerTransition(
        plan=tmp_path / "transition.json",
        result=tmp_path / "transition.result.json",
        generation=0,
    )
    common = {
        "format": "tapdb-issuance-transition/v1",
        "operation": "role-prefix-transition",
        "native_version": "19.0.3",
        "attribution": asdict(replace(actor, operation_id=str(uuid4()))),
        "target": {
            **endpoint.identity()["config"],
            "issuance_profile": old,
            "hostaddr": "",
        },
        "operator": config["operator_user"],
        "physical_target": physical,
        "euid_format": {"changes": False},
        "new_profile": new,
    }
    original = _seal({**common, "status": "planned", "expected_profile": old})
    applied = _seal(
        {
            **common,
            "status": "applied",
            "plan_sha256": original["sha256"],
            "previous_profile": old,
            "applied_at": "2026-12-18T00:00:00+00:00",
        }
    )
    selection.plan.write_text(json.dumps(original))
    selection.result.write_text(json.dumps(applied))
    monkeypatch.setattr(
        postgres, "operator_session", lambda *a, **k: nullcontext(MagicMock())
    )
    monkeypatch.setattr(postgres, "physical_target", lambda *_: physical)
    monkeypatch.setattr(postgres, "assert_operator_role", Mock())
    monkeypatch.setattr(
        postgres, "inspect_runtime_binding", Mock(return_value=({}, {}))
    )
    monkeypatch.setattr(postgres, "require_identity_bindings", Mock())
    monkeypatch.setattr(postgres.schema, "release_plan", Mock(return_value=({}, [])))
    with journal(path, family, "owner", write=True) as log:
        yield Migration(
            log=log,
            target=endpoint,
            source=None,
            mode="internal",
            work=tmp_path,
            attribution=actor,
            applied_issuer_transition=selection,
        )


def test_idle_recognition_commits_once_and_resume_cannot_replay(
    recognition, monkeypatch
):
    runner = recognition
    log = runner.log
    before = log.current()
    plan = runner.prepare()
    assert log.current() == before
    evidence = plan["applied_issuer_transition"]
    assert evidence["previous_profile"] == before.issuer
    assert evidence["new_profile"] == plan["previous_issuer"] == plan["target_issuer"]
    assert "issuance" not in plan["stages"]
    assert plan["destination"]["physical_target"]["server_address"] == "192.0.2.5/32"
    # Stop after acceptance but before the first stage acquires a writer fence.
    with monkeypatch.context() as stopped:
        stopped.setattr(log, "intent", Mock(side_effect=InterruptedError))
        with pytest.raises(InterruptedError):
            runner.run(plan, resume=False)
    assert log.current() == replace(
        before, active=runner.op, generation=1, issuer=evidence["new_profile"]
    )
    assert log.events(runner.op)[0]["detail"]["applied_issuer_transition"] == evidence
    with pytest.raises(RecoveryError, match="busy"):
        runner.run(plan, resume=False)
    monkeypatch.setattr(runner, "_execute", lambda *_: {})
    runner.run(plan, resume=True)
    assert len([e for e in log.events(runner.op) if e["phase"] == "accepted"]) == 1
    assert log.current().floors == before.floors


def test_evidence_and_binding_drift_prevent_acceptance(recognition, monkeypatch):
    runner = recognition
    initial = runner.log.current()
    plan = runner.prepare()
    with pytest.raises(RecoveryError, match="generation"):
        runner.run({**plan, "generation": 1}, resume=False)
    with monkeypatch.context() as changed:
        changed.setattr(
            postgres, "inspect_runtime_binding", Mock(return_value=({}, None))
        )
        with pytest.raises(RecoveryError, match="existing runtime binding"):
            runner.run(plan, resume=False)
    path = runner.applied_issuer_transition.result
    result = json.loads(path.read_text())
    path.write_text(json.dumps(_seal({**result, "plan_sha256": "unrelated"})))
    with pytest.raises(RecoveryError, match="Invalid original"):
        runner.run(plan, resume=False)
    assert runner.log.current() == initial
    assert runner.log.events(runner.op) == []
