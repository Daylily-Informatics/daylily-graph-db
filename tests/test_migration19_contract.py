"""TapDB 19 journal ownership, command routing and release SQL selection."""

import json
from pathlib import Path
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest

from daylily_tapdb import migration_identity
from daylily_tapdb.cli import migration19 as cli
from daylily_tapdb.migration19 import RecoveryError, adopt, journal, schema, state
from daylily_tapdb.security_context import Attribution
from tests.test_migration_run import recovery as recovery


def test_empty_family_and_changed_generator_inputs_fail_closed(recovery, tmp_path):
    path, family, handoff = recovery
    for change in ({"actor": ""}, {"actor": "owner", "binding": {}}):
        with pytest.raises(RecoveryError):
            adopt(tmp_path / "invalid", handoff, **change)
    for invalid in (
        {"format": "old"},
        {"positions": {}},
        {"member": {}, "members": [{}]},
        {"family_id": None},
        {"historical_roles": {}},
        {"authorization": " "},
        {"floors": [{"name": "counter", "value": -1}]},
        {"floors": [{"name": "lost", "value": 1}]},
        {
            "definitions": [
                *handoff["definitions"],
                {**handoff["definitions"][0], "increment_by": 2},
            ]
        },
    ):
        with pytest.raises(RecoveryError):
            adopt(tmp_path / "invalid", {**handoff, **invalid}, actor="owner")
    with pytest.raises(RecoveryError, match="absolute recovery"):
        adopt(Path("relative"), handoff, actor="owner")
    for invalid in (Path("relative"), tmp_path / "missing"):
        with pytest.raises(RecoveryError):
            with journal(invalid, family, "owner", write=False):
                pytest.fail("unbound journal")
    with pytest.raises(RecoveryError, match="attribution"):
        with journal(path, family, "", write=False):
            pytest.fail("anonymous journal")
    with journal(path, str(uuid4()), "owner", write=False) as log:
        with pytest.raises(RecoveryError, match="foreign"):
            log.current()


def test_stale_writer_cannot_reserve_or_replace_a_checkpoint(recovery):
    path, family, _ = recovery
    op = str(uuid4())
    with journal(path, family, "owner", write=True) as log:
        with pytest.raises(RecoveryError, match="distinct"):
            log.start(family, {}, generation=0)
        with pytest.raises(RecoveryError, match="Unknown"):
            log.operation(op)
        log.start(op, {}, generation=0)
        with pytest.raises(RecoveryError, match="Stale stage"):
            log.intent(op, "export", generation=0)
        attempt = log.intent(op, "export", generation=1)
        with pytest.raises(RecoveryError, match="does not own"):
            log.intent(op, "import", generation=2)
        with pytest.raises(RecoveryError, match="reservation attempt"):
            log.reserve(op, "export", attempt=attempt + 1, sequences=[], floors=[])
        with pytest.raises(RecoveryError, match="definition"):
            log.reserve(
                op,
                "export",
                attempt=attempt,
                sequences=[],
                floors=[{"name": "other", "value": 3}],
            )
        with pytest.raises(RecoveryError, match="quarantine attempt"):
            log.retain_acl(op, "export", attempt + 1, {})
        with pytest.raises(RecoveryError, match="no longer owns"):
            log.interrupted(op, "export", attempt + 1, "late")
        assert log.current().floors == {"counter": 30}
        assert log.operation(op)["status"] == "pending"


def test_release_sql_is_incremental_and_rejects_drift(monkeypatch):
    target = {"schema_name": "managed"}
    connection = MagicMock()
    monkeypatch.setattr(schema, "_apply_operator_context", Mock())
    tracking = []
    monkeypatch.setattr(schema, "_tracking_rows", lambda conn: tracking)
    with pytest.raises(RecoveryError, match="baseline"):
        schema.release_plan(connection, target)
    tracking.append({"filename": schema.BASE})
    planned, statements = schema.release_plan(connection, target)
    assert schema.REFRESH in planned["migrations"]
    assert schema.WRITER_REFERENCES in planned["migrations"]
    assert (
        sum(
            sql.count("CREATE OR REPLACE FUNCTION tapdb_can_register_object_reference")
            for sql in statements
        )
        == 1
    )
    assert set(planned["indexes"]) == schema._REQUIRED
    assert any("CREATE TRIGGER" in sql for sql in statements)
    with pytest.raises(RecoveryError, match="plan changed"):
        schema.install(connection, target, {})
    assert not connection.exec_driver_sql.called
    applied = schema.install(connection, target, planned)
    assert applied["status"] == "applied"
    assert connection.exec_driver_sql.call_count == len(statements)
    tracking.extend({"filename": name} for name in planned["migrations"])
    monkeypatch.setattr(schema, "index_changes", lambda *_: {})
    current, statements = schema.release_plan(connection, target)
    assert current["status"] == "current" and statements == []
    monkeypatch.setattr(schema, "_migration_assets", lambda *a, **kw: [])
    with pytest.raises(RecoveryError, match="Missing managed"):
        schema.release_plan(connection, target)


def test_release_planner_preserves_one_shot_data_repairs(monkeypatch):
    conn = MagicMock()
    target = {"schema_name": "managed"}
    monkeypatch.setattr(schema, "require_base", lambda *_: {schema.BASE})
    assets = [
        {"filename": schema.REFRESH, "sha256": "managed", "expanded_source": "bundle"},
        {
            "filename": "20261217_000000_future.sql",
            "allowed_transformations": ["repair"],
            "allowed_new_rows": [],
            "expanded_source": "BEGIN;\nSELECT current_user;\nCOMMIT;",
        },
    ]
    monkeypatch.setattr(schema, "_migration_assets", lambda *a, **kw: assets)
    with pytest.raises(RecoveryError, match="release-specific"):
        schema.release_plan(conn, target)
    assets[1]["allowed_transformations"] = []
    plan, statements = schema.release_plan(conn, target)
    assert plan["migrations"][0] == assets[1]["filename"]
    assert statements[0].strip() == "SELECT current_user;"
    with pytest.raises(RecoveryError, match="Incomplete"):
        schema.index_changes(conn, "managed", "")
    fresh = schema._asset_path("tapdb_schema.sql").read_text()
    conn.execute.return_value.mappings.return_value = [
        {"name": "idx_generic_instance_singleton_global", "relation": "other"}
    ]
    with pytest.raises(RecoveryError, match="another table"):
        schema.index_changes(conn, "managed", fresh)


def test_installed_tenant_migration_preserves_existing_supersession(tmp_path):
    directory = schema._asset_path("tapdb_schema.sql").parent / "migrations"
    paths = migration_identity.migration_asset_paths
    installed = migration_identity._INSTALLED_IDENTITY
    original = migration_identity._GLOBAL_IDENTITY
    assert paths(directory, applied_names={installed}) == paths(
        directory, applied_names=set()
    )
    assert directory / "supersessions" / installed in paths(
        directory, applied_names=set()
    )
    assert directory / original in paths(directory, applied_names={original})
    with pytest.raises(
        migration_identity.MigrationPreflightError, match="Inconsistent"
    ):
        paths(directory, applied_names={original, installed})
    for name in (
        original,
        migration_identity._TENANT_IDENTITY,
        migration_identity._LAST_PRE_ADOPTION,
    ):
        (tmp_path / name).touch()
    with pytest.raises(
        migration_identity.MigrationPreflightError, match="Missing identity"
    ):
        paths(tmp_path, applied_names=set())


def test_restoring_grants_preserves_constrained_audit_ownership(monkeypatch):
    conn = Mock()
    cfg = {
        "database": "restored",
        "schema_name": "managed",
        "operator_user": "operator",
    }
    monkeypatch.setattr(schema, "grant_audit_sequences", Mock())
    monkeypatch.setattr(schema, "enforce_audit_read_grants", Mock())
    schema.restore_grants(conn, cfg)
    assert conn.exec_driver_sql.call_count == 3
    assert all(
        "REVOKE EXECUTE" in c.args[0] for c in conn.exec_driver_sql.call_args_list[:2]
    )
    schema.enforce_audit_read_grants.assert_called_once_with(
        conn, database="restored", schema="managed", defer_runtime_grants=True
    )


@pytest.fixture
def operator(recovery, tmp_path, monkeypatch):
    path, family, _ = recovery
    actor = Attribution(
        "human", "operator", "owner", "migration", str(uuid4()), str(uuid4())
    )
    monkeypatch.setattr(cli, "invocation_attribution", lambda: actor)
    monkeypatch.setattr(
        cli,
        "get_db_config",
        lambda **kwargs: {"database": "control" if kwargs else "target"},
    )
    monkeypatch.setattr(cli, "emit_document", Mock())
    monkeypatch.setattr(cli, "preview_or_emit", lambda payload: payload)
    monkeypatch.setattr(cli, "dry_run_requested", lambda: False)
    monkeypatch.setattr(cli.ccyo_out, "emit_error_json", Mock())
    config = tmp_path / "control.yml"
    config.touch()
    target = {
        "control_config": str(config),
        "provider_contract": None,
        "observer_config": None,
    }
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            {
                "family": family,
                "work": str(tmp_path),
                "target": target,
                "source": None,
                "sequence_mappings": {},
            }
        )
    )
    return dict(
        request=request,
        state=path,
        plan=tmp_path / "plan.json",
        internal_update_only=True,
    )


def test_cli_plan_explicit_apply_resume_and_reconcile(operator, monkeypatch):
    service = Mock(op=str(uuid4()))
    service.prepare.return_value = {"status": "planned"}
    monkeypatch.setattr(cli, "Migration", Mock(return_value=service))
    monkeypatch.setattr(cli, "Endpoint", Mock())
    assert cli.migrate(**operator) == {"status": "planned"}
    monkeypatch.setattr(cli, "dry_run_requested", lambda: True)
    assert cli.migrate(**operator, apply=True)["dry_run"]
    assert not service.run.called
    monkeypatch.setattr(cli, "dry_run_requested", lambda: False)
    service.run.return_value = {"status": "awaiting_approval"}
    with pytest.raises(SystemExit) as exc:
        cli.migrate(**operator, apply=True)
    assert exc.value.code == 3
    service.run.return_value = {"status": "completed"}
    cli.migrate(**operator, apply=True, resume=True, accept_euid_format_change="2.0.0")
    assert service.run.call_args.kwargs["acceptance"] == "2.0.0"
    cli.migrate(**operator, apply=True, reconcile_stage="binding", attempt=4)
    service.reconcile.assert_called_once_with(
        {"status": "planned"}, attempt=4, stage="binding", rollback=None
    )
    assert cli.emit_document.call_args.args[0]["status"] == "reconciled"


def test_cli_binds_only_explicit_strict_euid_cutoffs(operator, monkeypatch):
    path = operator["request"]
    request = json.loads(path.read_text())
    assert cli.Request.model_validate(request).euid_cutoff is None
    frozen = cli.Request.model_validate({**request, "euid_cutoff": "frozen_source"})
    assert frozen.euid_cutoff == "frozen_source"
    for value in (
        None,
        "latest",
        {},
        [],
        {"counter": True},
        {"counter": 0},
        {"counter": "3"},
        {"counter": 3.0},
        {"counter": -1},
    ):
        with pytest.raises(cli.ValidationError):
            cli.Request.model_validate({**request, "euid_cutoff": value})
    cutoff = {"abc_instance_seq": 8, "def_instance_seq": None}
    path.write_text(json.dumps({**request, "euid_cutoff": cutoff}))
    service = Mock()
    service.prepare.return_value = {"euid_cutoff": cutoff}
    factory = Mock(return_value=service)
    monkeypatch.setattr(cli, "Migration", factory)
    monkeypatch.setattr(cli, "Endpoint", Mock())
    cli.migrate(**operator)
    assert factory.call_args.kwargs["euid_cutoff"] == cutoff


def test_cli_rejects_incompatible_modes_and_unattributed_requests(
    operator, monkeypatch
):
    for changes in (
        {"plan": Path("relative")},
        {"reconcile_stage": "backup"},
        {"attempt": 1},
        {"resume": True},
        {"skip_internal_update": True},
        {"internal_update_only": False},
    ):
        with pytest.raises(SystemExit) as failure:
            cli.migrate(**{**operator, **changes})
        assert failure.value.code == 2
    operator["request"].write_text(json.dumps({"unexpected": "private-input"}))
    with pytest.raises(SystemExit):
        cli.migrate(**operator)
    assert "private-input" not in cli.ccyo_out.emit_error_json.call_args.args[1]
    monkeypatch.setattr(cli, "invocation_attribution", lambda: None)
    with pytest.raises(SystemExit):
        cli.migrate(**operator)
    with pytest.raises(RecoveryError, match="absolute operator"):
        cli._config(Path("relative"))
    with pytest.raises(RecoveryError, match="absolute observer"):
        cli._endpoint(
            {},
            cli.Controls(
                control_config=operator["request"],
                provider_contract=None,
                observer_config=Path("relative"),
            ),
            {},
        )


def test_cli_init_adopt_and_status_use_separate_authorities(
    operator, recovery, monkeypatch, tmp_path
):
    path, family, doc = recovery
    handoff = tmp_path / "handoff.json"
    handoff.write_text(json.dumps(doc))
    adopted = tmp_path / "adopted.sqlite"
    assert cli.adopt_state(adopted, handoff)["member"] == doc["member"]
    assert not adopted.exists()
    cli.adopt_state(adopted, handoff, apply=True)
    assert cli.emit_document.call_args.args[0]["status"] == "adopted"
    with pytest.raises(SystemExit):
        cli.adopt_state(adopted, handoff, apply=True)
    operation = str(uuid4())
    with journal(adopted, family, "owner", write=True) as log:
        log.start(operation, {"mode": "internal"}, generation=0)
    cli.status(adopted, family, operation)
    result = cli.emit_document.call_args.args[0]
    assert result["operation"]["id"] == result["active"] == operation
    with pytest.raises(SystemExit):
        cli.status(path, family, operation)
    init = Mock()
    monkeypatch.setattr(cli, "initialize_origin", init)
    target = tmp_path / "fresh"
    assert cli.init_state(target, family, handoff, "authorized")["status"] == "planned"
    assert not init.called
    cli.init_state(target, family, handoff, "authorized", apply=True)
    assert init.call_args.kwargs["actor"] == "owner"
    init.side_effect = RuntimeError("driver-details")
    with pytest.raises(SystemExit):
        cli.init_state(target, family, handoff, "authorized", apply=True)
    assert cli.ccyo_out.emit_error_json.call_args.args[-1] == "RuntimeError"
    assert state.FORMAT == doc["format"]
