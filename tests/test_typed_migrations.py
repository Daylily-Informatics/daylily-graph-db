"""Typed schema inspection and the real native operator lifecycle."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from daylily_tapdb import typed_migrations as typed
from daylily_tapdb.backup import receipts
from daylily_tapdb.backup.service import target_label
from daylily_tapdb.cli import framework_app
from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.runtime_principal import operator_connection
from tests.test_community_observer_pg import observer_target as observer_target
from tests.test_identity_inventory_helpers import verified_source_sequence_mappings


@pytest.fixture
def installed(observer_target):
    case = observer_target
    cmd = ["--config", case.cfg["config_path"], "db", "schema"]
    owner = case.pin["owner"]
    admin_cfg = get_db_config(config_path=case.observer_path)
    with operator_connection(admin_cfg) as admin:
        admin.exec_driver_sql(f'ALTER ROLE "{owner}" CREATEROLE')
    install = CliRunner().invoke(framework_app, [*cmd, "apply"])
    assert install.exit_code == 0, install.output
    with operator_connection(admin_cfg) as admin:
        admin.exec_driver_sql(f'ALTER ROLE "{owner}" NOCREATEROLE')
    schema = case.cfg["schema_name"]
    with operator_connection(case.cfg, isolation_level="REPEATABLE READ") as conn:
        conn.exec_driver_sql(f'CREATE TABLE "{schema}".extra_notes (label text)')
        conn.exec_driver_sql(
            f"""INSERT INTO "{schema}".extra_notes VALUES ('preserved')"""
        )
        mappings = verified_source_sequence_mappings(
            conn,
            schema_name=schema,
            source_schema_path=Path(__file__).resolve().parents[1]
            / "schema"
            / "tapdb_schema.sql",
        )
    desc = {
        "dependencies": [],
        "schema_version": typed.VERSION,
        "class": "M-2",
        "owner_repo_name": case.target["owner_repo_name"],
        "schema_name": schema,
        "assets_sha256": typed.content_hash(typed.packaged_assets()),
        "requires": [{"table": "extra_notes", "column": "label", "type": "text"}],
        "operation": {
            "add_nullable": "extra_comment",
            "type": "text",
            "table": "extra_notes",
        },
    }
    backup_journal = case.journal.parent / "backup-journal"
    backup = receipts.write_receipt(
        backup_journal,
        operation=receipts.OPERATION_CREATE,
        status=receipts.STATUS_SUCCEEDED,
        actor=receipts.Actor(surface=receipts.SURFACE_CLI),
        target_label=target_label(case.cfg),
        backup_class="full",
        backup_id="local disposable copy",
    )
    point = {
        "mode": "logical",
        "receipt_id": backup.receipt_id,
        "backup_receipts_dir": str(backup_journal),
        "target": case.target,
        "asset_sha256": typed.content_hash(desc),
        "approved_by": "fixture owner",
        "point_id": "local disposable copy",
        "single_service_runbook": "recreate isolated fixture",
        "coverage": "through_fence",
        "later_writes": "no writers",
    }
    return case, typed.MigrationRequest(
        dict(case.target, sequence_mappings=mappings),
        desc,
        case.journal,
        point,
        case.pin,
        service_label=target_label(case.cfg),
    )


@pytest.mark.parametrize("output_failure", [False, True])
def test_cli_install_and_apply(installed, tmp_path, output_failure, monkeypatch):
    case, req = installed
    runner = CliRunner()

    def save(filename, payload):
        path = tmp_path / filename
        path.write_text(json.dumps(payload))
        return str(path)

    desc = save("descriptor", req.descriptor)
    base = [
        "--config",
        case.cfg["config_path"],
        "db",
        "schema",
        "typed-migration",
        "--descriptor",
        desc,
    ]
    output = str(tmp_path / "out")
    pre = str(tmp_path / "review")
    logical = save("point", req.recovery_point)
    args = [
        *base,
        "--provider-contract",
        save("provider", case.pin),
        "--receipts-dir",
        str(case.journal),
        "--sequence-mappings",
        save("mappings", req.target["sequence_mappings"]),
        "--recovery-point",
        logical,
    ]
    for bad in [[], ["--apply"], ["--dry-run", "--preflight-receipt", pre]]:
        res = runner.invoke(framework_app, [*base, *bad, "--receipt", output])
        assert res.exit_code == 2, res.output
    review = runner.invoke(framework_app, [*args, "--dry-run", "--receipt", pre])
    assert review.exit_code == 0, (review.output, review.exception)
    assert "three hyphens" in review.stderr
    initial = json.loads(Path(pre).read_text())
    assert initial["row_verification_passes"] == 0
    assert initial["allocator_eligibility"]["journal_status"] == "unknown"
    assert initial["allocator_eligibility"]["live_eligibility"] == "unknown"
    if output_failure:

        def unavailable(*_):
            raise OSError("unavailable output")

        monkeypatch.setattr(
            "daylily_tapdb.cli.typed_migrations.write_json_receipt", unavailable
        )
    run = runner.invoke(
        framework_app,
        [
            *args,
            "--apply",
            "--receipt",
            output,
            "--preflight-receipt",
            pre,
            "--control-config",
            case.control["config_path"],
            "--observer-config",
            str(case.observer_path),
        ],
    )
    if output_failure:
        assert run.exit_code == 2
        error = json.loads(run.stderr)["error"]
        assert error["code"] == "typed_migration_committed_output_error"
        assert error["details"]["status"] == "committed"
        assert error["details"]["recovery_receipt_id"]
        assert "unavailable output" not in run.output
        assert "committed and writer fence released" in run.output
        assert "Do not replay apply" in run.output
        return
    assert run.exit_code == 0, (run.output, run.exception)
    assert json.loads(Path(output).read_text())["status"] == "committed"
    compatible = {
        **req.descriptor,
        "class": "M-1",
        "operation": {},
        "requires": [
            {"table": "extra_notes", "column": "extra_comment", "type": "text"}
        ],
        "dependencies": [typed.content_hash(req.descriptor)],
    }
    save("descriptor", compatible)
    decision = str(tmp_path / "decision")
    checked = runner.invoke(framework_app, [*base, "--dry-run", "--receipt", decision])
    assert checked.exit_code == 0, checked.output
    assert json.loads(Path(decision).read_text())["status"] == "compatible"

    # A successful no-advance transaction reserves every exposed next value.
    # A subsequent column plan can explain those conflicts from the journal.
    second = {
        **req.descriptor,
        "operation": dict(req.descriptor["operation"], add_nullable="extra_label"),
        "dependencies": compatible["dependencies"],
    }
    save("descriptor", second)
    save("point", dict(req.recovery_point, asset_sha256=typed.content_hash(second)))
    next_plan = str(tmp_path / "next-plan")
    with monkeypatch.context() as patch:
        patch.setattr(
            typed.sequences,
            "capture_sequence_inventory",
            lambda *a, **kw: pytest.fail("planning must not scan generators"),
        )
        followup = runner.invoke(
            framework_app, [*args, "--dry-run", "--receipt", next_plan]
        )
    assert followup.exit_code == 0, followup.output
    warning = json.loads(Path(next_plan).read_text())
    assert warning["status"] == "review-required"
    advice = warning["allocator_eligibility"]
    assert advice["journal_status"] == "retained-conflict"
    assert advice["live_eligibility"] == "unknown"
    assert "full db schema migrate" in advice["guidance"]
    assert advice["conflicts"]
    assert all(
        row["recorded_next"] == row["retained_floor"] for row in advice["conflicts"]
    )
    monkeypatch.setattr(
        typed.sequences,
        "acquire_database_writer_fence",
        lambda *a, **kw: pytest.fail("conflict must be detected before fencing"),
    )
    with case.owner_session() as owner, case.control_session() as control:
        request = replace(
            req,
            descriptor=second,
            recovery_point=dict(
                req.recovery_point, asset_sha256=typed.content_hash(second)
            ),
        )
        with pytest.raises(
            ValueError, match="must exceed floor.*full db schema migrate"
        ):
            typed.apply_typed_migration(
                owner, request, warning, control_connection=control
            )
    schema = case.cfg["schema_name"]
    with operator_connection(case.cfg) as conn:
        assert conn.exec_driver_sql(
            f'SELECT label, extra_comment FROM "{schema}".extra_notes'
        ).one() == ("preserved", None)


def test_compatibility_and_review(installed, monkeypatch):
    case, req = installed

    def no_inventory(*args, **kwargs):
        pytest.fail("catalog inspection cannot read an allocator inventory")

    monkeypatch.setattr(typed.sequences, "capture_sequence_inventory", no_inventory)

    def plan(r):
        with operator_connection(
            case.cfg, isolation_level="REPEATABLE READ", read_only=True
        ) as conn:
            return typed.plan_typed_migration(conn, r)

    compatible = replace(
        req,
        descriptor={**req.descriptor, "class": "M-1", "operation": {}},
        receipts_dir=None,
        recovery_point=None,
    )
    result = plan(compatible)
    assert result["status"] == "compatible"
    assert not result["writer_fence"] and result["recovery"] is None
    assert not case.journal.exists()
    index = {"preview_index": "notes_idx", "table": "extra_notes", "column": "label"}
    desc = {**req.descriptor, "class": "M-3", "operation": index}
    preview = replace(
        req,
        descriptor=desc,
        recovery_point=dict(req.recovery_point, asset_sha256=typed.content_hash(desc)),
    )
    reviewed = plan(preview)
    assert reviewed["operation_reads"] == "one whole relation"
    assert reviewed["status"] == "review-required"

    def apply(r, reviewed):
        with case.owner_session() as owner, case.control_session() as control:
            typed.apply_typed_migration(owner, r, reviewed, control_connection=control)

    with pytest.raises(ValueError, match="separate review"):
        apply(preview, reviewed)
    for change, match in [
        ({"class": "M-4"}, "full"),
        ({"schema_version": "unknown"}, "descriptor version"),
        ({"schema_name": "wrong"}, "Target schema"),
        ({"owner_repo_name": "wrong"}, "different service"),
        ({"dependencies": ["unknown"]}, "digests"),
        ({"requires": []}, "capability"),
        (
            {"requires": [{"table": "extra_notes", "column": "label", "type": "uuid"}]},
            "capability",
        ),
        ({"assets_sha256": "other"}, "incompatible"),
        ({"dependencies": ["0" * 64]}, "incompatible"),
        ({"operation": {"sql": "arbitrary"}}, "exactly"),
        ({"operation": dict(req.descriptor["operation"], default="val")}, "exactly"),
        ({"operation": dict(req.descriptor["operation"], table="other")}, "owned"),
        ({"operation": dict(req.descriptor["operation"], table='foo"')}, "identifier"),
        (
            {"operation": dict(req.descriptor["operation"], type="varchar(10)")},
            "approved",
        ),
        (
            {"operation": dict(req.descriptor["operation"], add_nullable="uid")},
            "extra_",
        ),
        (
            {"class": "M-3", "operation": dict(index, column="absent")},
            "existing column",
        ),
    ]:
        with pytest.raises(ValueError, match=match):
            plan(replace(req, descriptor={**req.descriptor, **change}))
    for minimum in ("M-1", "M-4"):
        with pytest.raises(ValueError, match="full review"):
            plan(replace(req, minimum_evidence=minimum))
    with pytest.raises(ValueError, match="journal"):
        plan(replace(req, receipts_dir=None))
    with pytest.raises(ValueError, match="full backup"):
        plan(replace(req, service_label="different service"))
    with pytest.raises(ValueError, match="Unsupported engine"):
        plan(replace(req, target=dict(req.target, engine_type="unknown")))
    original = plan(req)
    with pytest.raises(ValueError, match="journal"):
        apply(replace(req, receipts_dir=None), original)
    with pytest.raises(ValueError, match="Stale"):
        apply(
            replace(
                req, recovery_point=dict(req.recovery_point, approved_by="changed")
            ),
            original,
        )
    schema = case.cfg["schema_name"]
    with operator_connection(case.cfg) as conn:
        conn.exec_driver_sql(
            f'ALTER TABLE "{schema}".extra_notes ADD COLUMN details text'
        )
    with pytest.raises(ValueError, match="Stale"):
        apply(req, original)
    with operator_connection(case.cfg) as conn:
        conn.exec_driver_sql(
            f'ALTER TABLE "{schema}".extra_notes ADD COLUMN extra_comment text'
        )
    with pytest.raises(ValueError, match="already exists"):
        plan(req)
    with operator_connection(case.cfg) as conn:
        conn.exec_driver_sql(
            f'ALTER TABLE "{schema}"._tapdb_migrations ADD COLUMN auxiliary text'
        )
    with pytest.raises(ValueError, match="tracker"):
        plan(compatible)


def test_recovery_contract_and_scope(tmp_path):
    target = {"engine_type": "aurora"}
    pin = {"region": "region", "cluster_resource_id": "cluster"}
    point = {
        "target": target,
        "mode": "aurora",
        "point_id": "snapshot",
        "approved_by": "owner",
        "asset_sha256": typed.content_hash({}),
        "coverage": "account_for_writes",
        "single_service_runbook": "isolated restore",
        "later_writes": "apply archived service writes",
        **pin,
    }
    req = typed.MigrationRequest(target, {}, tmp_path, point, pin, {"name": "reviewed"})
    assert typed._recovery(req, target)["point"] == point
    for change, match in [
        ({"region": "different"}, "cluster"),
        ({"cluster_resource_id": "different"}, "cluster"),
        ({"target": {}}, "another"),
        ({"approved_by": ""}, "Incomplete"),
        ({"later_writes": ""}, "Incomplete"),
        ({"coverage": "unknown"}, "Incomplete"),
        ({"single_service_runbook": ""}, "Incomplete"),
        ({"mode": "ignore"}, "logical"),
    ]:
        with pytest.raises(ValueError, match=match):
            typed._recovery(replace(req, recovery_point={**point, **change}), target)
    with pytest.raises(ValueError, match="family"):
        typed._recovery(replace(req, recovery_family=None), target)


def test_uncertain_operations_fail_closed(monkeypatch):
    monkeypatch.setattr(typed.legacy, "_migration_assets", lambda _: [])
    with pytest.raises(ValueError, match="Missing packaged"):
        typed.packaged_assets()


def test_journal_advice_never_uses_a_sibling_position(monkeypatch, tmp_path):
    target = {"database": "fixture"}
    physical = {"database_oid": 1}
    row = {
        "name": "fixture_seq",
        "increment_by": 2,
        "last_value": 7,
        "is_called": True,
        "start_value": 1,
        "min_value": 1,
        "max_value": 101,
        "cycle": False,
        "cache_size": 1,
    }
    previous = {
        "target": target,
        "physical_target": physical,
        "sequences": [row],
        "sha256": "local",
    }
    sibling = {
        **previous,
        "physical_target": {"database_oid": 2},
        "sequences": [dict(row, last_value=21)],
        "sha256": "sibling",
    }
    retained = {
        "inventories": [previous, sibling],
        "floors": [{"name": "fixture_seq", "value": 7, "source": "observed"}],
    }
    monkeypatch.setattr(
        typed.recovery, "retained_recovery_state", lambda *a, **kw: retained
    )
    state = typed._allocator_advice(tmp_path, target, physical, None)
    assert state["journal_status"] == "clear-at-observation"
    family = {
        "pending": {},
        "floors": [{"name": "fixture_seq", "value": 9, "source": "family"}],
    }
    state = typed._allocator_advice(tmp_path, target, physical, family)
    assert state["inventory_sha256"] == "local"
    assert state["conflicts"] == [
        {"name": "fixture_seq", "recorded_next": 9, "retained_floor": 9}
    ]
    assert len(retained["floors"]) == 1
    retained["inventories"] = [sibling]
    state = typed._allocator_advice(tmp_path, target, physical, family)
    assert state["journal_status"] == "unknown"
    assert state["unobserved_generators"] == ["fixture_seq"]
    with pytest.raises(ValueError, match="pending recovery family"):
        typed._allocator_advice(
            tmp_path, target, physical, dict(family, pending={"a": 1})
        )


@pytest.mark.parametrize("failure", ["before_sql", "ambiguous", "after_commit"])
def test_failure_preserves_journal_and_gate(installed, monkeypatch, failure):
    from daylily_tapdb.backup.receipts import read_receipts

    case, req = installed

    def fail(*args, **kwargs):
        raise RuntimeError("injected incident")

    if failure == "before_sql":
        monkeypatch.setattr(typed, "_add_column", fail)
        expected = "uncommitted"
    elif failure == "ambiguous":
        expected = "commit uncertain"
        execute = typed._add_column

        def lose_response(conn, plan):
            execute(conn, plan)
            commit = conn.dialect.do_commit

            def commit_then_fail(dbapi):
                commit(dbapi)
                conn.dialect.do_commit = commit
                fail()

            monkeypatch.setattr(conn.dialect, "do_commit", commit_then_fail)

        monkeypatch.setattr(typed, "_add_column", lose_response)
    else:
        monkeypatch.setattr(typed.sequences, "record_sequence_advance_outcome", fail)
        expected = "committed"
    with (
        case.observe(),
        case.owner_session() as owner,
        case.control_session() as control,
    ):
        with owner.begin():
            plan = typed.plan_typed_migration(owner, req)
        with pytest.raises(ValueError, match=f"migration {expected}.*journal") as error:
            typed.apply_typed_migration(owner, req, plan, control_connection=control)
        if failure != "before_sql":
            assert "Do not rerun --apply" in str(error.value)
            assert str(case.journal) in str(error.value)
        with owner.begin():
            assert not owner.exec_driver_sql(
                "SELECT datallowconn FROM pg_database WHERE datname=current_database()"
            ).scalar_one()
            cols = typed._columns(
                owner, plan["catalog"]["relations"]["extra_notes"]["oid"]
            )
            assert ("extra_comment" in cols) == (failure != "before_sql")
        evidence = read_receipts(case.journal)
        assert any(item.detail.get("phase") == "intent" for item in evidence)
        assert any(item.detail.get("phase") == "aborted" for item in evidence) == (
            failure == "before_sql"
        )


def test_event_triggers_and_family_membership(installed):
    from uuid import uuid4

    case, req = installed
    with case.owner_session() as owner:
        with owner.begin():
            inventory = typed.sequences.capture_sequence_inventory(
                owner, schema_name=case.target["schema_name"], target=req.target
            )
    case.journal.mkdir()
    family = typed.recovery.build_recovery_family(
        family_id=str(uuid4()),
        origin_inventory=inventory,
        receipts_dirs=[case.journal.resolve()],
    )
    req = replace(req, recovery_family=family, receipts_dir=case.journal.resolve())
    with operator_connection(case.cfg, isolation_level="REPEATABLE READ") as conn:
        plan = typed.plan_typed_migration(conn, req)
        assert plan["recovery"]["family_sha256"] == typed.content_hash(family)
    admin = dict(case.cfg, operator_user=case.pin["observer"])
    with operator_connection(admin) as privileged:
        privileged.exec_driver_sql("""CREATE FUNCTION public.observe_ddl() RETURNS event_trigger
            LANGUAGE plpgsql AS $$ BEGIN RETURN; END $$""")
        privileged.exec_driver_sql("""CREATE EVENT TRIGGER notify_ddl ON ddl_command_end
            EXECUTE FUNCTION public.observe_ddl()""")
    with operator_connection(case.cfg, isolation_level="REPEATABLE READ") as conn:
        with pytest.raises(ValueError, match="event triggers"):
            typed.plan_typed_migration(conn, req)
