"""Exercise actual stage transitions and journal writes with isolated transport doubles."""

from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest

from daylily_tapdb.issuance import profile_from_config
from daylily_tapdb.migration19 import (
    Endpoint,
    Migration,
    RecoveryError,
    engine,
    journal,
    postgres,
    schema,
)
from daylily_tapdb.security_context import Attribution
from daylily_tapdb.sequences import build_sequence_advance_plan
from tests.test_migration_run import recovery as recovery
from tests.test_runtime_principal import cfg as cfg
from tests.test_sequence_protection import inventory as sealed_inventory
from tests.test_sequence_protection import state as generator


@pytest.fixture
def rig(cfg, recovery, tmp_path, monkeypatch):
    """Replace external I/O only. Keep real profile, scope and journal logic."""
    _, _, handoff = recovery
    sequence = {
        **handoff["definitions"][0],
        "allocated_floor": 31,
        "assigned_floor": 30,
    }
    target = Endpoint(cfg, {**cfg, "database": "control"}, None, None, {})
    source = replace(target, cfg={**cfg, "database": "outgoing"})
    actor = Attribution(
        "human", "operator", "owner", "migration", str(uuid4()), str(uuid4())
    )
    ids = {cfg["database"]: 101, "outgoing": 102}
    control = MagicMock()
    conn = MagicMock()
    conn.execute.return_value.scalar_one_or_none.return_value = None

    def execute(statement, *args, **kwargs):
        value = MagicMock()
        value.mappings.return_value.one_or_none.return_value = None
        value.scalar_one_or_none.return_value = None
        value.scalar_one.return_value = (
            "snapshot"
            if "pg_export_snapshot" in str(statement)
            else profile_from_config(cfg).native_fields()
        )
        return value

    conn.execute.side_effect = execute
    monkeypatch.setattr(
        postgres,
        "operator_session",
        lambda selected, **kw: nullcontext(
            control if selected["database"] == "control" else conn
        ),
    )
    monkeypatch.setattr(postgres, "community_observer", lambda *_: nullcontext())
    monkeypatch.setattr(
        postgres, "physical_target", lambda _, t: {"database_oid": ids[t["database"]]}
    )
    monkeypatch.setattr(postgres, "assert_operator_role", Mock())
    monkeypatch.setattr(postgres, "apply_transaction_context", Mock())
    inventory = {
        "sequences": [sequence],
        "physical_target": {"database_oid": 101},
        "missing_generators": [],
    }
    monkeypatch.setattr(
        postgres.sequences,
        "capture_sequence_inventory",
        lambda conn, *, schema_name, target: {
            **inventory,
            "physical_target": {"database_oid": ids[target["database"]]},
        },
    )
    advances = [{"name": "counter", "next_value": 42}]
    monkeypatch.setattr(
        postgres.sequences,
        "build_sequence_advance_plan",
        Mock(return_value={"advances": advances}),
    )
    monkeypatch.setattr(
        postgres.sequences,
        "apply_sequence_advance_plan",
        Mock(return_value={"status": "applied"}),
    )
    monkeypatch.setattr(
        postgres.sequences,
        "record_sequence_advance_outcome",
        Mock(return_value={"status": "committed"}),
    )
    monkeypatch.setattr(
        postgres.fence,
        "control_state",
        lambda _, t: {
            "database": t["database"],
            "control_database": "control",
            "database_oid": ids[t["database"]],
            "datallowconn": True,
            "operator_role": cfg["operator_user"],
            "owner_role": cfg["operator_user"],
        },
    )
    for name in (
        "lock_session",
        "provider_evidence",
        "worker_baseline",
        "exclusive_acl",
        "census",
        "quarantine_acl",
    ):
        monkeypatch.setattr(postgres.fence, name, Mock())
    monkeypatch.setattr(
        postgres.fence, "acl_snapshot", Mock(return_value={"runtime": "connect"})
    )
    monkeypatch.setattr(
        postgres.fence,
        "acquire_database_writer_fence",
        Mock(return_value={"intent_receipt_id": "intent", "fence": "closed"}),
    )
    monkeypatch.setattr(
        postgres.fence,
        "release_database_writer_fence",
        Mock(return_value={"phase": "released"}),
    )
    monkeypatch.setattr(
        postgres.service,
        "connection_config_for_role",
        lambda cfg, role: {**cfg, "user": cfg["operator_user"]},
    )
    monkeypatch.setattr(postgres.engine, "client_env", lambda *_: {})
    launch = Mock(return_value=SimpleNamespace(ok=True, returncode=0))
    monkeypatch.setattr(postgres.engine, "run_command", launch)
    monkeypatch.setattr(
        schema, "require_base", Mock(return_value={schema.BASE, schema.REFRESH})
    )
    monkeypatch.setattr(
        schema,
        "release_plan",
        Mock(
            return_value=({"status": "apply", "migrations": ["current"]}, ["managed"])
        ),
    )
    monkeypatch.setattr(schema, "restore_grants", Mock())
    bind = Mock(
        return_value={
            "scope": {"role": "runtime"},
            "status": "applied",
        }
    )
    monkeypatch.setattr(engine, "bind_runtime_principal", bind)
    return SimpleNamespace(
        source=source,
        target=target,
        actor=actor,
        bind=bind,
        launch=launch,
        conn=conn,
        inventory=inventory,
        definitions=handoff["definitions"],
        work=tmp_path,
    )


def start(rig, mode, *, change=False):
    target, source = rig.target, rig.source if mode != "internal" else None
    origin = source or target
    family = str(uuid4())
    path = rig.work / family
    postgres.initialize_origin(
        path,
        family=family,
        cfg=origin.cfg,
        mappings={},
        actor="owner",
        authorization="first writer",
    )
    if change:
        new = {**target.cfg["issuance_profile"], "template_prefix": "TX"}
        target = replace(target, cfg={**target.cfg, "issuance_profile": new})
    return (
        path,
        family,
        dict(
            target=target,
            source=source,
            attribution=rig.actor,
            mode=mode,
            work=rig.work,
        ),
    )


@pytest.fixture
def exact(rig):
    # An uncached draw can be consumed even when its transaction rolled back.
    used = generator(
        name="abc_instance_seq",
        mapping={"kind": "prefix", "prefix": "ABC"},
        increment_by=1,
        assigned_floor=7,
    )
    unused = generator(
        name="def_instance_seq",
        mapping={"kind": "prefix", "prefix": "DEF"},
        increment_by=1,
        start_value=15,
        last_value=15,
        allocated_floor=None,
        is_called=False,
    )
    rig.inventory["sequences"] = [generator(), used, unused]

    def plan(current, *, floors):
        return build_sequence_advance_plan(
            sealed_inventory(*current["sequences"]), floors=floors
        )

    postgres.sequences.build_sequence_advance_plan.side_effect = plan
    return {"abc_instance_seq": 8, "def_instance_seq": None}


def test_frozen_source_consumes_the_existing_backup_inventory(rig, exact):
    path, family, kwargs = start(rig, "internal")
    with journal(path, family, "owner", write=True) as log:
        service = Migration(log=log, euid_cutoff="frozen_source", **kwargs)
        plan = service.prepare()
        assert plan["euid_cutoff"] == "frozen_source"
        results = service.run(plan, resume=False)["results"]
        assert results["backup"]["euid_cutoff"] == exact
        assert results["allocators"]["euid_cutoff"] == exact
        assert results["allocators"]["euid_next"] == {
            "abc_instance_seq": 9,
            "def_instance_seq": 15,
        }


@pytest.mark.parametrize(
    "change",
    [
        {"assigned_floor": 12},
        {"cache_size": 5, "assigned_floor": 8},
        {"is_called": False, "allocated_floor": None, "last_value": 2},
        {"is_called": False, "allocated_floor": None, "assigned_floor": None},
    ],
)
def test_frozen_source_never_infers_consumption_from_rows(rig, exact, change):
    rig.inventory["sequences"][1].update(change)
    path, family, kwargs = start(rig, "internal")
    with journal(path, family, "owner", write=True) as log:
        service = Migration(log=log, euid_cutoff="frozen_source", **kwargs)
        with pytest.raises(RecoveryError, match="ambiguous consumption"):
            service.run(service.prepare(), resume=False)
        assert not rig.launch.called


def test_binding_cannot_complete_after_unexpected_draw(rig, exact):
    def drift(*args, **kwargs):
        if kwargs.get("apply"):
            rig.inventory["sequences"][1].update(last_value=9, allocated_floor=9)
        return rig.bind.return_value

    rig.bind.side_effect = drift
    path, family, kwargs = start(rig, "internal")
    with journal(path, family, "owner", write=True) as log:
        service = Migration(log=log, euid_cutoff=exact, **kwargs)
        with pytest.raises(RecoveryError, match="reviewed next value"):
            service.run(service.prepare(), resume=False)
        assert log.current().active is not None


def test_frozen_source_cannot_select_a_copy(rig, exact):
    path, family, kwargs = start(rig, "both")
    with journal(path, family, "owner", write=True) as log:
        with pytest.raises(RecoveryError, match="in-place"):
            Migration(log=log, euid_cutoff="frozen_source", **kwargs)


@pytest.mark.parametrize("mode", ["internal", "both", "transfer"])
def test_exact_cutoff_binds_source_inventory_and_preserves_unused_start(
    rig, exact, mode
):
    path, family, kwargs = start(rig, mode)
    with journal(path, family, "owner", write=True) as log:
        service = Migration(log=log, euid_cutoff=exact, **kwargs)
        plan = service.prepare()
        assert plan["euid_cutoff"] == exact
        assert "euid_cutoff" not in Migration(log=log, **kwargs).prepare()
        with pytest.raises(RecoveryError, match="euid_cutoff"):
            Migration(log=log, **kwargs).run(plan, resume=False)
        with pytest.raises(RecoveryError, match="euid_cutoff"):
            service.run({**plan, "euid_cutoff": {}}, resume=False)
        assert log.current().active is None
        outcome = service.run(plan, resume=False)
        for stage in ("backup" if mode == "internal" else "export", "allocators"):
            result = outcome["results"][stage]
            assert result["euid_cutoff"] == exact
            assert result["euid_next"] == {
                "abc_instance_seq": 9,
                "def_instance_seq": 15,
            }
            assert result["euid_evidence"]["abc_instance_seq"]["assigned_floor"] == 7
        assert log.current().floors["object_uid_seq"] == 11
        changed = {**exact, "abc_instance_seq": 9}
        with pytest.raises(RecoveryError, match="euid_cutoff"):
            Migration(log=log, euid_cutoff=changed, **kwargs).run(plan, resume=True)


@pytest.mark.parametrize(
    ("change", "cutoff", "name"),
    [
        ({}, {"def_instance_seq": None}, "abc_instance_seq"),
        ({}, {"abc_instance_seq": 8, "object_uid_seq": 8}, "object_uid_seq"),
        ({"cache_size": 5}, None, "abc_instance_seq"),
        ({"increment_by": 2}, None, "abc_instance_seq"),
        ({"assigned_floor": 9}, None, "abc_instance_seq"),
        (
            {
                "is_called": False,
                "last_value": 10,
                "allocated_floor": None,
                "assigned_floor": 8,
            },
            None,
            "abc_instance_seq",
        ),
    ],
)
def test_exact_source_mismatch_stops_before_dump(rig, exact, change, cutoff, name):
    rig.inventory["sequences"][1].update(change)
    path, family, kwargs = start(rig, "internal")
    with journal(path, family, "owner", write=True) as log:
        service = Migration(
            log=log, euid_cutoff=exact if cutoff is None else cutoff, **kwargs
        )
        with pytest.raises(RecoveryError, match=name):
            service.run(service.prepare(), resume=False)
        assert not rig.launch.called
        postgres.sequences.apply_sequence_advance_plan.assert_not_called()


def test_exact_cutoff_accepts_forward_repair_to_assigned_high_water(rig, exact):
    rig.inventory["sequences"][1].update(assigned_floor=12, cache_size=5)
    exact["abc_instance_seq"] = 12

    def repaired(*args, **kwargs):
        rig.inventory["sequences"][1].update(
            last_value=13, is_called=False, allocated_floor=None
        )
        return {"status": "applied"}

    postgres.sequences.apply_sequence_advance_plan.side_effect = repaired
    path, family, kwargs = start(rig, "internal")
    with journal(path, family, "owner", write=True) as log:
        service = Migration(log=log, euid_cutoff=exact, **kwargs)
        result = service.run(service.prepare(), resume=False)
        assert result["results"]["allocators"]["euid_next"]["abc_instance_seq"] == 13
        assert log.current().floors["abc_instance_seq"] == 13


def test_exact_cutoff_rejects_unlisted_target_issuer_allocator(rig, exact):
    path, family, kwargs = start(rig, "both", change=True)
    with journal(path, family, "owner", write=True) as log:
        service = Migration(log=log, euid_cutoff=exact, **kwargs)
        with pytest.raises(RecoveryError, match="_instance_seq outside euid_cutoff"):
            service.prepare()
        assert log.current().active is None


def test_exact_cutoff_blocks_prior_reservation(rig, exact):
    path, family, kwargs = start(rig, "internal")
    with journal(path, family, "owner", write=True) as log:
        previous = str(uuid4())
        log.start(previous, {}, generation=log.current().generation)
        attempt = log.intent(
            previous, "allocators", generation=log.current().generation
        )
        log.reserve(
            previous,
            "allocators",
            attempt=attempt,
            sequences=rig.inventory["sequences"],
            floors=[{"name": "abc_instance_seq", "value": 9}],
        )
        log.finish(previous, "allocators", {}, attempt=attempt, terminal=True)
        service = Migration(log=log, euid_cutoff=exact, **kwargs)
        with pytest.raises(RecoveryError, match="abc_instance_seq"):
            service.run(service.prepare(), resume=False)
        assert log.current().floors["abc_instance_seq"] == 9
        postgres.sequences.apply_sequence_advance_plan.assert_not_called()


def test_exact_cutoff_stops_before_reserving_an_inexact_advance(rig, exact):
    path, family, kwargs = start(rig, "internal")
    postgres.sequences.build_sequence_advance_plan.side_effect = None
    postgres.sequences.build_sequence_advance_plan.return_value = {
        "advances": [{"name": "abc_instance_seq", "next_value": 10}]
    }
    with journal(path, family, "owner", write=True) as log:
        service = Migration(log=log, euid_cutoff=exact, **kwargs)
        with pytest.raises(RecoveryError, match="abc_instance_seq"):
            service.run(service.prepare(), resume=False)
        assert log.current().floors["abc_instance_seq"] == 8
        postgres.fence.acquire_database_writer_fence.assert_not_called()
        postgres.sequences.apply_sequence_advance_plan.assert_not_called()


@pytest.mark.parametrize("mode", ["internal", "transfer", "both"])
def test_selected_stages_retain_history_and_restore_under_fence(rig, mode):
    path, family, kwargs = start(rig, mode)
    with journal(path, family, "owner", write=True) as log:
        service = Migration(log=log, **kwargs)
        plan = service.prepare()
        assert "object_reference_access" not in plan
        assert log.current().active is None and not rig.launch.called
        assert log.current().allocator_floors() == [
            {"name": "counter", "value": 31, "source": "recovery:" + family}
        ]
        progress = []
        outcome = service.run(plan, resume=False, progress=progress.append)
        assert outcome["status"] == "completed"
        assert log.current().active is None and log.current().floors["counter"] == 42
        assert log.current().member == plan["destination"]
        assert [e["stage"] for e in progress if e["status"] == "committed"] == plan[
            "stages"
        ]
        assert [
            e["stage"] for e in log.events(service.op) if e["phase"] == "original_acl"
        ] == [s for s in plan["stages"] if s.endswith("_quarantine")]
        dump = rig.launch.call_args_list[0]
        assert dump.args[0][0] == "pg_dump" and "snapshot" in dump.args[0]
        assert "PGOPTIONS" in dump.kwargs["env"]
        if mode == "internal":
            assert rig.launch.call_count == 1 and outcome["transfer"] == "skipped"
        else:
            assert rig.launch.call_args.args[0][0] == "pg_restore"
            assert outcome["results"]["export"]["source"] == "closed"
            assert log.member_position(plan["active_member"]) is not None
        assert outcome["sql"]["status"] == (
            "skipped" if mode == "transfer" else "applied"
        )
        assert schema.restore_grants.call_count == (2 if mode == "both" else 1)
        assert rig.bind.call_count == 2
        assert service.run(plan, resume=True)["status"] == "completed"
        assert rig.bind.call_count == 2


def test_issuer_transition_uses_reviewed_receipt_and_previous_binding(rig, monkeypatch):
    path, family, kwargs = start(rig, "both", change=True)
    with journal(path, family, "owner", write=True) as log:
        service = Migration(log=log, **kwargs)
        plan = service.prepare()
        transition = Mock(
            side_effect=[
                {
                    "physical_target": plan["destination"]["physical_target"],
                    "euid_format": "same",
                    "sha256": "reviewed",
                },
                {"new_profile": plan["target_issuer"], "status": "applied"},
            ]
        )
        monkeypatch.setattr(engine, "transition_issuance_profile", transition)
        result = service.run(plan, resume=False)
        assert result["issuance"] == "applied"
        first, second = transition.call_args_list
        assert first.kwargs["receipt_path"] == second.kwargs["receipt_path"]
        assert first.kwargs["apply"] is False and second.kwargs["apply"] is True
        assert log.current().issuer == plan["target_issuer"]


def test_invalid_destination_or_issuer_never_starts_quarantine(rig):
    path, family, kwargs = start(rig, "both")
    with journal(path, family, "owner", write=True) as log:
        service = Migration(log=log, **kwargs)
        for override in (
            {"work": Path("relative")},
            {"source": None},
            {"attribution": replace(rig.actor, actor_subject="other")},
            {"source": replace(rig.source, mappings={"other": []})},
            {"source": replace(rig.source, cfg={**rig.source.cfg, "domain_code": "A"})},
        ):
            with pytest.raises(RecoveryError):
                Migration(log=log, **{**kwargs, **override})
        plan = service.prepare()
        for override in (
            {"mode": "internal"},
            {"stages": ["binding"]},
            {"active_member": plan["destination"]},
        ):
            with pytest.raises(RecoveryError):
                service.run({**plan, **override}, resume=False)
        with pytest.raises(RecoveryError):
            service.run(plan, resume=False, acceptance="2.0.0")
        service.target = service.source
        with pytest.raises(RecoveryError, match="unused destination"):
            service.prepare()
        service.source = rig.target
        with pytest.raises(RecoveryError, match="active physical"):
            service.prepare()
        service.source = replace(
            rig.source,
            cfg={
                **rig.source.cfg,
                "issuance_profile": {
                    **rig.source.cfg["issuance_profile"],
                    "template_prefix": "TX",
                },
            },
        )
        with pytest.raises(RecoveryError, match="active issuer"):
            service.prepare()
        assert log.current().active is None


def test_operator_transport_rejects_different_control_and_drift(rig, monkeypatch):
    target = rig.target
    with pytest.raises(RecoveryError, match="different control"):
        replace(target, control=target.cfg)
    with pytest.raises(RecoveryError, match="Aurora"):
        replace(
            target,
            cfg={**target.cfg, "engine_type": "aurora"},
            control={**target.control, "engine_type": "aurora"},
        )
    member = target.member(rig.conn)
    wrong = {**member, "physical_target": {"database_oid": 99}}
    with pytest.raises(RecoveryError, match="changed physical"):
        with target.exclusive(wrong):
            pytest.fail("must never acquire exclusive access")
    with pytest.raises(RecoveryError, match="session"):
        with target.session(wrong):
            pytest.fail("must never use the foreign connection")
    with pytest.raises(RecoveryError, match="Installed issuer"):
        target.inspect(
            empty=False,
            issuer={**target.cfg["issuance_profile"], "template_prefix": "TX"},
            update=True,
        )
    result = MagicMock()
    result.scalar_one_or_none.return_value = 1
    rig.conn.execute.side_effect = None
    rig.conn.execute.return_value = result
    with pytest.raises(RecoveryError, match="no service schema"):
        target.restore(member, Path("archive"))
    assert not rig.launch.called
    monkeypatch.setattr(
        schema,
        "release_plan",
        Mock(return_value=({"status": "current", "migrations": []}, [])),
    )
    assert (
        target.update(member, {"status": "current", "migrations": []})["status"]
        == "current"
    )
    assert not schema.restore_grants.called


def test_export_error_persists_pending_stage_without_driver_secrets(rig):
    path, family, kwargs = start(rig, "internal")
    with journal(path, family, "owner", write=True) as log:
        service = Migration(log=log, **kwargs)
        plan = service.prepare()
        rig.launch.return_value = SimpleNamespace(ok=False, returncode=9)
        with pytest.raises(RecoveryError, match="pg_dump exited 9"):
            service.run(plan, resume=False)
        assert log.operation(service.op)["stage"] == "backup"
        with pytest.raises(RecoveryError, match="active operation"):
            service.prepare()
        with pytest.raises(RecoveryError, match="Reconcile"):
            service.run(plan, resume=True)
        with pytest.raises(RecoveryError, match="original operation"):
            service.run({**plan, "sql": {}}, resume=True)
        assert log.events(service.op)[-1]["detail"]["reason"] == "pg_dump exited 9"


def test_missing_generators_prevent_startup_and_restore(rig, monkeypatch):
    rig.inventory["missing_generators"] = ["counter"]
    with pytest.raises(RecoveryError, match="Missing native"):
        start(rig, "internal")
    with pytest.raises(RecoveryError, match="retained generators"):
        postgres.retain(Mock(), "op", "backup", 1, rig.inventory)
    monkeypatch.setattr(schema, "require_base", Mock(return_value={schema.BASE}))
    with pytest.raises(RecoveryError, match="handoff"):
        start(rig, "internal")


def test_uncertain_restore_requires_specific_owner_resolution_before_retry(rig):
    import json

    path, family, kwargs = start(rig, "transfer")
    rig.launch.side_effect = [
        SimpleNamespace(ok=True, returncode=0),
        SimpleNamespace(ok=False, returncode=4),
    ]
    with journal(path, family, "owner", write=True) as log:
        service = Migration(log=log, **kwargs)
        plan = service.prepare()
        with pytest.raises(RecoveryError, match="pg_restore exited 4"):
            service.run(plan, resume=False)
        stage = "import"
        attempt = log.operation(service.op)["attempt"]
        with pytest.raises(RecoveryError, match="exact pending"):
            service.reconcile(plan, attempt=attempt - 1, stage=stage)
        with pytest.raises(RecoveryError, match="recovery disposition"):
            service.reconcile(plan, attempt=attempt, stage=stage)
        with pytest.raises(RecoveryError, match="absolute"):
            service.reconcile(
                plan, attempt=attempt, stage=stage, rollback=Path("relative")
            )
        decision = rig.work / "decision.json"
        evidence = rig.work / "restore.txt"
        decision.write_text(
            json.dumps(
                {
                    "format": "tapdb-no-commit/19",
                    "operation": service.op,
                    "family": family,
                    "target": plan["destination"],
                    "source": plan["active_member"],
                    "stage": stage,
                    "attempt": attempt,
                    "operator": "owner",
                    "outcome": "rolled_back",
                    "native_evidence": str(evidence),
                }
            )
        )
        with pytest.raises(RecoveryError, match="no-commit decision"):
            service.reconcile(plan, attempt=attempt, stage=stage, rollback=decision)
        evidence.write_text("Owner disposition for the failed restore")
        service.reconcile(plan, attempt=attempt, stage=stage, rollback=decision)
        rig.launch.side_effect = None
        result = service.run(plan, resume=True)
        assert result["status"] == "completed"
        assert [call.args[0][0] for call in rig.launch.call_args_list] == [
            "pg_dump",
            "pg_restore",
            "pg_restore",
        ]


@pytest.mark.parametrize("stage", ["issuance", "binding"])
def test_reconcile_applied_receipt_uses_exact_review_and_physical_target(rig, stage):
    import json

    path, family, kwargs = start(rig, "both", change=stage == "issuance")
    with journal(path, family, "owner", write=True) as log:
        service = Migration(log=log, **kwargs)
        plan = service.prepare()
        log.start(service.op, plan, generation=plan["generation"])
        if stage == "issuance":
            planned = log.intent(
                service.op, "issuance_plan", generation=log.current().generation
            )
            receipt = rig.work / "review.json"
            log.finish(
                service.op, "issuance_plan", {"receipt": str(receipt)}, attempt=planned
            )
        attempt = log.intent(service.op, stage, generation=log.current().generation)
        if stage == "binding":
            receipt = rig.work / service.op / str(attempt) / "binding.json"
            receipt.parent.mkdir(parents=True)
        receipt.write_text(json.dumps({"sha256": "reviewed"}))
        result_path = receipt.with_suffix(".result.json")
        expected = {
            **plan["target"]["config"],
            "issuance_profile": plan["previous_issuer"],
        }
        result = {
            "status": "applied",
            "target": expected,
            "plan_sha256": "reviewed",
            "new_profile": plan["target_issuer"],
            "physical_target": plan["destination"]["physical_target"],
        }
        result_path.write_text(json.dumps({**result, "plan_sha256": "other"}))
        with pytest.raises(RecoveryError, match="bound native"):
            service.reconcile(plan, stage=stage, attempt=attempt)
        if stage == "issuance":
            result_path.write_text(
                json.dumps({**result, "physical_target": {"database_oid": 103}})
            )
            with pytest.raises(RecoveryError, match="Foreign issuer"):
                service.reconcile(plan, stage=stage, attempt=attempt)
        result_path.write_text(json.dumps(result))
        service.reconcile(plan, stage=stage, attempt=attempt)
        assert log.results(service.op)[stage]["reconciled"]
        if stage == "binding":
            assert log.current().active is None
        else:
            assert log.current().issuer == plan["target_issuer"]
