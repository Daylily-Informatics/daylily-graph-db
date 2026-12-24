"""Frozen owner evidence with an isolated PostgreSQL scope reader."""

import json
import sys
from contextlib import nullcontext
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest

from daylily_tapdb.backup.service import inventory_target
from daylily_tapdb.identity_inventory import seal_receipt
from daylily_tapdb.issuance import profile_from_config
from daylily_tapdb.migration19 import (
    BoundMember,
    RecoveryError,
    RenamedMember,
    adopt,
    adopt_bound_member,
    adopt_renamed_member,
    journal,
    renamed,
)
from daylily_tapdb.runtime_principal import _seal, _target
from daylily_tapdb.security_context import Attribution
from tests.test_migration_run import recovery as recovery
from tests.test_runtime_principal import cfg as cfg
from tests.test_sequence_protection import inventory, state
from tools import tapdb18_handoff as exporter


def _scope(target):
    return {
        "config_identity": target["config_path"],
        "schema_name": target["schema_name"],
        "domain_code": target["domain_code"],
        "issuer_app_code": target["owner_repo_name"],
        "tenant_id": target["tenant_id"],
        "allow_global_rows": False,
        "additional_tenant_ids": [],
    }


@pytest.fixture
def rename_case(recovery, cfg, tmp_path, monkeypatch):
    _, family, outgoing = recovery
    operation = str(uuid4())
    # A retained prefix must be valid under both the historical and current alphabets.
    roles = {
        "generic": "GX",
        "template": "TX",
        "lineage": "SP",
        "instances": {"old": "GX"},
    }
    v1 = {"version": 1, "mode": "canonical", "role_prefixes": roles}
    v2 = {
        "version": 2,
        "mode": "canonical",
        "site": "LAB",
        "spec_version": "2.0.0",
        "registry_revision": "first",
        "role_prefixes": roles,
    }
    renamed_v2 = {**v2, "role_prefixes": {**roles, "instances": {"new": "GX"}}}
    active = {**renamed_v2, "registry_revision": "second"}
    shared = {
        **cfg,
        "engine_type": "aurora",
        "host": "writer.example.org",
        "hostaddr": "",
        "cluster_identifier": "test",
        "region": "us-west-2",
        "tenant_id": str(uuid4()),
        "sslrootcert": str(tmp_path / "ca.pem"),
        "allow_global_claims": False,
    }

    def config(name, profile):
        return {
            **shared,
            "database": name + "_db",
            "schema_name": name + "_schema",
            "owner_repo_name": name,
            "user": name + "_user",
            "client_id": name,
            "database_name": name + "_db",
            "config_path": str(tmp_path / (name + ".yaml")),
            "issuance_profile": profile,
        }

    def write(name, document):
        path = tmp_path / name
        path.write_text(json.dumps(document))
        return path

    def member(target):
        return {
            "target": inventory_target(target),
            "physical_target": {
                "database": target["database"],
                "database_oid": 101,
                "server_address": "192.0.2.5/32",
                "server_port": target["port"],
            },
        }

    old = _target(config("old", v1))
    current = {**config("new", active), "hostaddr": "192.0.2.5"}
    previous = member(old)
    previous["target"]["config_identity"] = str(tmp_path / "restoration.yaml")
    new = member(current)
    archive = {
        "receipt": str(tmp_path / "journal/entry.json"),
        "inventory_sha256": "old-inventory",
        "family_sha256": "family",
        "origin": previous,
    }
    history = {
        **outgoing,
        "format": renamed.HISTORY,
        "issuer": v1,
        "member": previous,
        "positions": {str(tmp_path / "journal"): "end", "archived_member": archive},
        "members": [previous],
    }
    binding = _seal(
        {
            "format": "tapdb-runtime-principal/v1",
            "operation": "bind",
            "status": "applied",
            "target": old,
            "scope": _scope(old),
            "applied_at": "2026-01-01T00:00:00Z",
            "plan_sha256": "original",
        }
    )

    def pair(name, target, profile, hour, change):
        actor = Attribution(
            "human", "operator", "owner", "test", str(uuid4()), str(uuid4())
        )
        common = {
            "format": "tapdb-issuance-transition/v1",
            "operation": "role-prefix-transition",
            "native_version": "18.0.4",
            "target": target,
            "physical_target": member(target)["physical_target"],
            "operator": target["operator_user"],
            "attribution": asdict(actor),
            "euid_format": {"changes": change},
            "new_profile": profile,
        }
        plan = _seal(
            {
                **common,
                "status": "planned",
                "expected_profile": target["issuance_profile"],
            }
        )
        result = _seal(
            {
                **common,
                "status": "applied",
                "plan_sha256": plan["sha256"],
                "previous_profile": target["issuance_profile"],
                "applied_at": f"2026-01-01T0{hour}:00:00Z",
                "accepted_euid_spec_version": "2.0.0" if change else None,
            }
        )
        return {
            "plan": write(name + ".json", plan),
            "result": write(name + ".result.json", result),
        }

    def owner(name, hour, **evidence):
        return write(
            name + ".json",
            {
                "operation": name,
                "status": "committed",
                "at": f"2026-01-01T0{hour}:00:00Z",
                **evidence,
            },
        )

    count = {
        "generic_instance": 5,
        "generic_template": 4,
        "generic_instance_lineage": 3,
    }
    seq = state(
        **history["definitions"][0],
        last_value=15,
        allocated_floor=15,
        assigned_floor=12,
    )
    frozen = inventory(seq, state(), schema_name=current["schema_name"], **new)
    selection = RenamedMember(
        reservations={},
        family=family,
        database_oid=101,
        authorization="owner approval",
        operation_id=operation,
        previous_role="old",
        renamed_role="new",
        original_binding=write("bind.json", binding),
        upgrade=pair("upgrade", old, v2, 1, True),
        names=owner("names", 2, databases=[current["database"]], login_count=1),
        controls=owner(
            "controls",
            3,
            login=current["user"],
            identity_bindings=8,
            prior_registry="first",
            routines=1,
        ),
        transition=pair(
            "registry", _target(config("new", renamed_v2)), active, 4, False
        ),
        records=owner("records", 5, operation_id=operation, updated=count),
        inventory=write("inventory.json", frozen),
    )
    conn = MagicMock()
    session = Mock(return_value=nullcontext(conn))
    monkeypatch.setattr(renamed, "operator_session", session)
    monkeypatch.setattr(renamed, "physical_target", lambda *_: new["physical_target"])
    monkeypatch.setattr(renamed, "assert_operator_role", Mock())
    monkeypatch.setattr(renamed, "require_identity_bindings", Mock())
    scope = _scope(_target(current))
    monkeypatch.setattr(
        renamed, "inspect_runtime_binding", Mock(return_value=(scope, scope))
    )
    return dict(
        path=tmp_path / "new.sqlite",
        history=history,
        selection=selection,
        cfg=current,
        actor="owner",
        plan=tmp_path / "review.json",
    )


def test_preview_adopt_and_preserve_previous_member(rename_case):
    case = rename_case
    history, path, family = case["history"], case["path"], case["selection"].family
    with pytest.raises(RecoveryError, match="explicit renamed-member"):
        adopt(path, history, actor="owner")
    assert adopt_renamed_member(**case, dry_run=True)["status"] == "planned"
    assert not case["plan"].exists()
    assert adopt_renamed_member(**case)["status"] == "planned"
    assert not path.exists()
    outcome = adopt_renamed_member(**case, apply=True)
    assert outcome["status"] == "adopted"
    assert renamed.operator_session.call_args.kwargs["read_only"] is True
    with journal(path, family, "owner", write=False) as log:
        checkpoint = log.current()
        assert checkpoint.active is None and checkpoint.generation == 0
        assert checkpoint.member == outcome["member"]
        assert checkpoint.issuer == case["cfg"]["issuance_profile"]
        assert checkpoint.historical_roles == history["historical_roles"]
        assert checkpoint.floors == {"counter": 30, "object_uid_seq": 8}
        (event,) = log.events(family)
        assert event["detail"]["members"] == [history["member"], outcome["member"]]
        evidence = event["detail"]["positions"]["renamed_member"]
        assert evidence["previous"] == history["member"]
        assert evidence["original_issuer"] == history["issuer"]
        assert len(evidence["transitions"]) == 2
    with pytest.raises(RecoveryError, match="unused"):
        adopt_renamed_member(**case, apply=True)


@pytest.fixture
def bound_case(rename_case, monkeypatch):
    case = rename_case
    selection = case["selection"]
    case["history"]["format"] = renamed.BOUND_HISTORY
    old = json.loads(selection.original_binding.read_text())["target"]
    first = json.loads(selection.upgrade.result.read_text())["new_profile"]
    final = {**first, "registry_revision": "second"}
    case["cfg"] = {
        **case["cfg"],
        **old,
        "hostaddr": "192.0.2.5",
        "issuance_profile": final,
    }
    physical = case["history"]["member"]["physical_target"]
    frozen = json.loads(selection.inventory.read_text())
    frozen.update(
        target=inventory_target(old),
        physical_target=physical,
        schema_name=old["schema_name"],
    )
    selection.inventory.write_text(json.dumps(seal_receipt(frozen)))
    fields = {
        "target": {**old, "issuance_profile": first},
        "physical_target": physical,
        "new_profile": final,
    }
    plan = _seal(
        {
            **json.loads(selection.transition.plan.read_text()),
            **fields,
            "expected_profile": first,
        }
    )
    result = _seal(
        {
            **json.loads(selection.transition.result.read_text()),
            **fields,
            "previous_profile": first,
            "plan_sha256": plan["sha256"],
        }
    )
    selection.transition.plan.write_text(json.dumps(plan))
    selection.transition.result.write_text(json.dumps(result))
    scope = _scope(old)
    monkeypatch.setattr(renamed, "physical_target", lambda *_: physical)
    monkeypatch.setattr(
        renamed, "inspect_runtime_binding", Mock(return_value=(scope, scope))
    )
    case["selection"] = BoundMember.model_validate(
        selection.model_dump(include=set(BoundMember.model_fields))
    )
    return case


def test_path_adoption_preserves_physical_member_and_both_transitions(bound_case):
    case = bound_case
    plan = adopt_bound_member(**case)
    assert plan["member"]["physical_target"] == plan["previous"]["physical_target"]
    assert plan["member"]["target"] == {
        **plan["previous"]["target"],
        "config_identity": case["cfg"]["config_path"],
    }
    assert not case["path"].exists()
    adopt_bound_member(**case, apply=True)
    with journal(case["path"], case["selection"].family, "owner", write=False) as log:
        detail = log.events(log.family)[0]["detail"]
        assert log.current().issuer == case["cfg"]["issuance_profile"]
        assert detail["positions"]["bound_member"]["original_issuer"]["version"] == 1
        assert len(detail["positions"]["bound_member"]["transitions"]) == 2
        assert "renamed_member" not in detail["positions"]


@pytest.mark.parametrize(
    "field", ["database", "schema_name", "owner_repo_name", "user", "tenant_id"]
)
def test_primary_rebinding_cannot_perform_a_rename_or_grant(bound_case, field):
    bound_case["cfg"][field] = str(uuid4()) if field == "tenant_id" else "foreign"
    with pytest.raises(ValueError):
        adopt_bound_member(**bound_case)
    assert not bound_case["plan"].exists()


@pytest.mark.parametrize(
    "issue",
    [
        "family",
        "pending",
        "issuer",
        "binding",
        "oid",
        "prefix",
        "registry",
        "records",
        "target",
        "tenant",
        "login",
        "scope",
        "missing",
        "definition",
        "review",
        "pin",
    ],
)
def test_rename_rejects_partial_or_foreign_evidence(rename_case, issue):
    case = rename_case
    request = case["selection"]
    if issue == "family":
        case["history"]["family_id"] = str(uuid4())
    elif issue == "pending":
        case["history"]["pending"] = {"writer": "unresolved"}
    elif issue == "issuer":
        case["history"]["historical_roles"] = {}
    elif issue == "binding":
        request.original_binding.write_text("{}")
    elif issue == "oid":
        case["selection"] = request.model_copy(update={"database_oid": 102})
    elif issue == "prefix":
        case["cfg"]["issuance_profile"]["role_prefixes"]["instances"]["new"] = "TX"
    elif issue == "registry":
        request.transition.result.write_text(request.upgrade.result.read_text())
    elif issue == "records":
        data = json.loads(request.records.read_text())
        data["status"] = "planned"
        request.records.write_text(json.dumps(data))
    elif issue == "target":
        case["cfg"]["cluster_identifier"] = "elsewhere"
    elif issue == "tenant":
        case["cfg"]["tenant_id"] = str(uuid4())
    elif issue == "login":
        case["cfg"]["user"] = "another_runtime"
    elif issue == "scope":
        renamed.inspect_runtime_binding.return_value = ({}, None)
    elif issue in ("missing", "definition"):
        data = json.loads(request.inventory.read_text())
        if issue == "missing":
            data["sequences"].pop(0)
        else:
            data["sequences"][0]["cache_size"] = 3
        request.inventory.write_text(json.dumps(seal_receipt(data)))
    elif issue == "review":
        adopt_renamed_member(**case)
        case["selection"] = request.model_copy(update={"authorization": "different"})
    elif issue == "pin":
        case["cfg"]["hostaddr"] = "192.0.2.6"
    with pytest.raises(ValueError):
        adopt_renamed_member(**case, apply=issue == "review")
    assert not case["path"].exists()


@pytest.mark.parametrize("issue", [None, "family", "detached"])
def test_export_distinguishes_origin_from_restored_member(tmp_path, monkeypatch, issue):
    origin = inventory()
    archived = inventory(
        target={**origin["target"], "config_identity": str(tmp_path / "old.yaml")},
        physical_target={**origin["physical_target"], "database_oid": 54321},
    )
    family = {
        "family_id": str(uuid4()),
        "origin": exporter._member_identity(origin),
        "receipts_dirs": [str(tmp_path)],
        "sha256": "family",
    }
    contract = {
        "recovery_family": {} if issue == "family" else family,
        "sequence_inventory": origin,
        "sha256": "source",
    }
    manifest = SimpleNamespace(
        backup_id="original",
        status="complete",
        source_contract={"sha256": "source", "recovery_family": family},
    )
    source = {
        **archived["target"],
        "config_path": archived["target"]["config_identity"],
        "issuance_profile": {"version": 1, "mode": "canonical"},
    }
    monkeypatch.setattr(exporter, "__version__", "18.0.4")
    monkeypatch.setattr(exporter, "get_db_config", Mock(return_value=source))
    monkeypatch.setattr(exporter, "validate_source_contract", Mock())
    monkeypatch.setattr(
        exporter.BackupManifest, "from_bytes", Mock(return_value=manifest)
    )
    monkeypatch.setattr(
        exporter,
        "_check_prefix_claimability",
        Mock(return_value=SimpleNamespace(status="ok", data={"retained_core": {}})),
    )
    monkeypatch.setattr(
        exporter,
        "recovery_family_state",
        Mock(
            return_value={
                "inventories": [origin] if issue == "detached" else [origin, archived],
                "family_sha256": "family",
                "journal_heads": {str(tmp_path): "end"},
                "members": [family["origin"], exporter._member_identity(archived)],
                "floors": [{"name": "object_uid_seq", "value": 29}],
                "pending": {},
            }
        ),
    )
    output = tmp_path / "history.json"
    original_record = SimpleNamespace(
        path=tmp_path / "renamed-member-receipt",
        detail={"inventories": [archived]},
    )
    monkeypatch.setattr(
        exporter,
        "read_journal",
        Mock(return_value=SimpleNamespace(unreadable=[], receipts=[original_record])),
    )
    argv = ["export", "--authorization", "operator", "--output", str(output)]
    for option, value in {
        "config": source,
        "manifest": {},
        "source-contract": contract,
        "family": family,
        "renamed-member-receipt": {"detail": {"inventories": [archived]}},
    }.items():
        path = tmp_path / option
        path.write_text(json.dumps(value))
        argv += ["--" + option, str(path)]
    monkeypatch.setattr(sys, "argv", argv)
    if issue:
        with pytest.raises(SystemExit):
            exporter.main()
        assert not output.exists()
        return
    exporter.main()
    history = json.loads(output.read_text())
    assert history["format"] == renamed.HISTORY
    assert history["member"] == exporter._member_identity(archived)
    assert history["positions"]["archived_member"]["origin"] == family["origin"]
    assert history["floors"][0]["value"] == 29
    assert history["issuer"] == profile_from_config(source).to_dict()
