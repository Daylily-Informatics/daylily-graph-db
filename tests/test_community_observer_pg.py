"""Control-only Compose observation on the disposable PostgreSQL cluster."""

import json
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool
from typer.testing import CliRunner

from daylily_tapdb.backup.receipts import read_receipts
from daylily_tapdb.cli import framework_app
from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.community_observer import VERSION, census_session, community_observer
from daylily_tapdb.identity_inventory import validate_target
from daylily_tapdb.runtime_principal import operator_connection, operator_session
from daylily_tapdb.sequence_fence import acl_snapshot, control_state
from daylily_tapdb.sequences import (
    SequenceProtectionError,
    acquire_database_writer_fence,
    apply_sequence_advance_plan,
    apply_writer_fence_takeover,
    build_sequence_advance_plan,
    build_writer_fence_takeover_plan,
    capture_sequence_inventory,
    record_sequence_advance_outcome,
    release_database_writer_fence,
    sequence_next_value,
)
from tests.postgres_fences import disposable_postgres_target
from tests.test_identity_inventory_helpers import verified_source_sequence_mappings


@dataclass(frozen=True)
class ObserverTarget:
    cfg: dict
    target: dict
    control: dict
    observer_path: Path
    pin: dict
    runtime_dsn: str
    journal: Path

    def observe(self):
        return community_observer(self.observer_path, self.control, self.pin)

    def owner_session(self):
        return operator_session(self.cfg, isolation_level="REPEATABLE READ")

    def control_session(self):
        return operator_session(self.control, isolation_level="REPEATABLE READ")

    def inventory(self, owner):
        with owner.begin():
            return capture_sequence_inventory(
                owner, schema_name=self.target["schema_name"], target=self.target
            )

    def acquire(self, owner, control, current, quarantine=None):
        return acquire_database_writer_fence(
            owner,
            control_connection=control,
            inventory=current,
            receipts_dir=self.journal,
            provider_contract=self.pin,
            quarantine_receipt=quarantine,
        )


@pytest.fixture
def observer_target(observer_cluster, tmp_path):
    pg_instance = observer_cluster

    # Both control logins use the same TCP endpoint as the owner on the target.
    # The fixture's initdb role remains the only administrator.
    def control_config(name, login):
        root = yaml.safe_load(pg_instance["config_path"].read_text(encoding="utf-8"))
        target = root["target"]
        target.update(engine_type="compose", database="postgres")
        target.pop("unix_socket_dir")
        target["operator"]["user"] = login
        path = tmp_path / name / "tapdb-config.yaml"
        path.parent.mkdir()
        path.write_text(yaml.safe_dump(root), encoding="utf-8")
        path.chmod(0o600)
        return path

    owner = "fence_owner_" + uuid4().hex
    observer_path = control_config("observer", pg_instance["operator_user"])
    observer_cfg = get_db_config(config_path=observer_path)
    control_path = control_config("control", owner)
    control = get_db_config(config_path=control_path)
    with operator_connection(observer_cfg) as admin:
        admin.exec_driver_sql(
            f'CREATE ROLE "{owner}" LOGIN NOSUPERUSER NOBYPASSRLS '
            "NOCREATEDB NOCREATEROLE NOREPLICATION"
        )

    # Use the fixture admin DSN for CREATE DATABASE only. The helper installs
    # an explicit runtime CONNECT grant, which recovery must restore exactly.
    db = disposable_postgres_target(
        dict(pg_instance, operator_user=owner, config_path=control_path),
        tmp_path / "target",
    )
    cfg = get_db_config(config_path=db["config_path"])
    schema = cfg["schema_name"]
    target = validate_target(dict(cfg, config_identity=cfg["config_path"]), schema)
    with operator_connection(observer_cfg, read_only=True) as admin:
        identity = (
            admin.execute(
                text("""
                SELECT c.system_identifier::text AS system_identifier,
                       current_setting('server_version_num')::int AS server_version_num,
                       d.oid::bigint AS database_oid, d.datdba::bigint AS owner_oid,
                       session_user::regrole::oid::bigint AS observer_oid
                FROM pg_control_system() c CROSS JOIN pg_database d
                WHERE d.datname=:database
            """),
                {"database": db["database"]},
            )
            .mappings()
            .one()
        )
    pin = {
        "schema_version": VERSION,
        "host": target["host"],
        "port": target["port"],
        "database": db["database"],
        "control_database": control["database"],
        "owner": owner,
        "observer": pg_instance["operator_user"],
        **identity,
    }
    return ObserverTarget(
        cfg, target, control, observer_path, pin, db["dsn"], tmp_path / "journal"
    )


@pytest.fixture
def observed(observer_target):
    schema = observer_target.cfg["schema_name"]
    with operator_connection(observer_target.cfg) as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        connection.exec_driver_sql(
            f'CREATE TABLE "{schema}".objects '
            "(uid bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY)"
        )
        connection.exec_driver_sql(f'INSERT INTO "{schema}".objects DEFAULT VALUES')
    return observer_target


@pytest.mark.parametrize(
    "drift", [None, "row", "allocator", "both", "schema", "refresh", "stale"]
)
def test_schema_migrate_cli_uses_control_observer(
    observer_target, tmp_path, monkeypatch, drift
):
    from daylily_tapdb import migration_identity
    from daylily_tapdb.cli import db

    case = observer_target
    # Exercise the Aurora-specific DDL with a real PostgreSQL sequence and a
    # real local fence. The fixture never impersonates an AWS provider.
    assert migration_identity._plan_sequence_refresh({"engine_type": "aurora"})
    assert not migration_identity._plan_sequence_refresh(case.target)
    refresh = drift in ("refresh", "allocator", "both", "stale")
    if refresh:
        monkeypatch.setattr(
            migration_identity, "_plan_sequence_refresh", lambda target: True
        )
    command = ["--config", case.cfg["config_path"], "db", "schema"]
    runner = CliRunner()
    # Only fresh schema installation needs to create the nonlogin audit writer.
    admin_cfg = get_db_config(config_path=case.observer_path)
    owner = case.pin["owner"]
    with operator_connection(admin_cfg) as admin:
        admin.exec_driver_sql(f'ALTER ROLE "{owner}" CREATEROLE')
    installed = runner.invoke(framework_app, [*command, "apply"])
    assert installed.exit_code == 0, installed.output
    with operator_connection(admin_cfg) as admin:
        admin.exec_driver_sql(f'ALTER ROLE "{owner}" NOCREATEROLE')

    # Reproduce the pre-migration audit schema in this unseeded target.
    migration = "20261213_150000_versioned_meridian_issuance.sql"
    schema = case.cfg["schema_name"]
    with operator_connection(case.cfg, isolation_level="REPEATABLE READ") as connection:
        if drift:
            connection.exec_driver_sql(
                f'CREATE TABLE "{schema}".sample (uid bigserial PRIMARY KEY, note text)'
            )
            if refresh:
                connection.exec_driver_sql(
                    f'ALTER SEQUENCE "{schema}".sample_uid_seq INCREMENT 3 CACHE 4'
                )
            connection.exec_driver_sql(f'INSERT INTO "{schema}".sample DEFAULT VALUES')
            if refresh:
                position_sql = f'SELECT last_value, is_called, log_cnt FROM "{schema}".sample_uid_seq'
                before = connection.exec_driver_sql(position_sql).one()
                assert before.log_cnt > 0
        for table in ("audit_log", "tapdb_history_baseline"):
            connection.exec_driver_sql(
                f'ALTER TABLE "{schema}".{table} DROP COLUMN lineage_parent_uid, '
                "DROP COLUMN lineage_child_uid"
            )
        connection.execute(
            text(f'DELETE FROM "{schema}"._tapdb_migrations WHERE filename=:migration'),
            {"migration": migration},
        )
        mappings = verified_source_sequence_mappings(
            connection,
            schema_name=schema,
            source_schema_path=Path(__file__).resolve().parents[1]
            / "schema"
            / "tapdb_schema.sql",
        )
    mapping_path = tmp_path / "sequences.json"
    mapping_path.write_text(json.dumps(mappings), encoding="utf-8")
    contract_path = tmp_path / "provider.json"
    contract_path.write_text(json.dumps(case.pin), encoding="utf-8")
    preflight = tmp_path / "preflight.json"
    result = tmp_path / "migration.json"
    migrate = [
        *command,
        "migrate",
        "--sequence-mappings",
        str(mapping_path),
        "--receipts-dir",
        str(case.journal),
    ]
    if drift is None:
        migrate.extend(["--inventory-workers", "4"])
    reviewed = runner.invoke(
        framework_app, [*migrate, "--dry-run", "--receipt", str(preflight)]
    )
    assert reviewed.exit_code == 0, reviewed.output
    if drift is None:
        assert "workers=4 rows_per_fetch=256 audit_rows_per_fetch=64" in reviewed.output
        migrate.extend(
            [
                "--inventory-rows-per-fetch",
                "4096",
                "--inventory-audit-rows-per-fetch",
                "1024",
            ]
        )
    pre = json.loads(preflight.read_text(encoding="utf-8"))
    planned = pre["allocator_recovery"].get("sequence_refresh", [])
    if refresh:
        assert {
            "name": "sample_uid_seq",
            "cache_size": 4,
            "log_cnt": before.log_cnt,
        } in planned
        assert all("log_cnt" not in item for item in pre["sequences"])
    else:
        assert not planned
    if drift == "stale":
        with operator_connection(case.cfg) as connection:
            connection.execute(
                text("SELECT nextval(:sequence)"),
                {"sequence": f'"{schema}".sample_uid_seq'},
            )
    if drift in ("row", "allocator", "both", "schema"):
        finalize = db.finalize_migration_recovery

        def inject_drift(connection, result, **kwargs):
            # Exercise the real comparisons in the new transaction. Its
            # rollback cannot undo the already committed SQL migration.
            if drift in ("row", "both"):
                connection.execute(
                    text(f'UPDATE "{schema}".sample SET note=:note'),
                    {"note": "PRIVATE ROW CONTENT"},
                )
            if drift in ("allocator", "both"):
                connection.execute(
                    text("SELECT nextval(:sequence)"),
                    {"sequence": f'"{schema}".sample_uid_seq'},
                )
            if drift == "schema":
                connection.exec_driver_sql(f'CREATE INDEX ON "{schema}".sample (note)')
            return finalize(connection, result, **kwargs)

        monkeypatch.setattr(db, "finalize_migration_recovery", inject_drift)
        if drift == "both":

            def deny_log(*args):
                raise PermissionError("read-only operations log")

            monkeypatch.setattr(db, "_log_operation", deny_log)
    applied = runner.invoke(
        framework_app,
        [
            *migrate,
            "--apply",
            "--preflight-receipt",
            str(preflight),
            "--receipt",
            str(result),
            "--establish-writer-fence",
            "--control-config",
            case.control["config_path"],
            "--provider-contract",
            str(contract_path),
            "--observer-config",
            str(case.observer_path),
        ],
    )
    if drift is None:
        from daylily_tapdb.inventory_execution import current_execution

        assert current_execution() is None
        assert (
            "workers=4 rows_per_fetch=4096 audit_rows_per_fetch=1024" in applied.output
        )
        assert "Native writer fence released" in applied.output
        committed = applied.output.split("Migration committed. Finalizing", 1)[1]
        assert "source_bytes=" in committed and "table_s=" in committed
        assert "Comparing committed identity" in committed
    if drift == "stale":
        assert applied.exit_code == 1, applied.output
        output = " ".join(applied.output.split())
        assert "allocator mismatch in sample_uid_seq" in output
        assert "No new fence acquired" in output
        assert "Migration committed" not in output
        return
    if drift and drift != "refresh":
        assert applied.exit_code == 1, applied.output
        output = " ".join(applied.output.split())
        if drift == "both":
            assert "read-only operations log" in output
        assert "Migration committed. Recovery pending. Do not rerun --apply." in output
        assert "Migration refused" not in output
        assert "PRIVATE ROW CONTENT" not in output
        assert ("identity mismatch" in output) == (drift != "allocator")
        if drift in ("row", "both"):
            assert "sample.note value changed" in output
        if drift == "schema":
            assert "sample undeclared schema change" in output and "indexes" in output
        if drift in ("allocator", "both"):
            assert "allocator mismatch in sample_uid_seq" in output
            assert "last_value" in output
        else:
            assert "allocator mismatch" not in output
        history = read_receipts(case.journal)
        assert history[-1].status == "pending_commit"
        assert history[0].receipt_id in output
        assert "Review the original recovery journal" in output
        assert not result.exists()
        with case.control_session() as control, control.begin():
            assert control_state(control, case.target)["datallowconn"] is False
        return
    assert applied.exit_code == 0, applied.output
    receipt = json.loads(result.read_text(encoding="utf-8"))
    assert receipt["migration_result"]["applied_migrations"] == [migration]
    assert receipt["recovery_completion"]["status"] == "committed"
    assert receipt["writer_fence_release"]["phase"] == "released"
    if refresh:
        result_data = receipt["migration_result"]
        assert result_data["recovery_intent"]["evidence"]["sequence_refresh"] == planned
        assert result_data["sequence_pre_state"] == result_data["sequence_post_state"]
        with operator_connection(case.cfg) as connection:
            assert connection.exec_driver_sql(position_sql).one() == (
                before.last_value,
                before.is_called,
                0,
            )
            assert (
                connection.execute(
                    text("SELECT nextval(:sequence)"),
                    {"sequence": f'"{schema}".sample_uid_seq'},
                ).scalar_one()
                == before.last_value + 3
            )


def test_census_uses_read_only_control_admin_without_granting_owner_visibility(
    observed,
):
    pin = observed.pin
    with observed.control_session() as control, observed.observe(), control.begin():
        assert control.exec_driver_sql("""
            SELECT rolsuper, pg_has_role(session_user,'pg_read_all_stats','MEMBER'),
                   pg_has_role(session_user,'pg_read_all_settings','MEMBER')
            FROM pg_roles WHERE rolname=session_user
        """).one() == (False, False, False)
        with census_session(control, pin["database"], pin["database_oid"]) as admin:
            assert admin.exec_driver_sql("""
                SELECT current_database(), session_user, current_setting('transaction_read_only')
            """).one() == (pin["control_database"], pin["observer"], "on")


def test_runtime_competitor_rejected_before_intent_or_closure(observed):
    runtime = create_engine(observed.runtime_dsn, poolclass=NullPool)
    with (
        observed.owner_session() as owner,
        observed.control_session() as control,
        observed.observe(),
        runtime.connect(),
    ):
        current = observed.inventory(owner)
        with pytest.raises(SequenceProtectionError, match="Allocator sessions"):
            observed.acquire(owner, control, current)
        with control.begin():
            assert control_state(control, observed.target)["datallowconn"] is True
        assert read_receipts(observed.journal) == []


def _recover_after_disconnect(case):
    # Drop all three physical sessions after the committed gate closure.
    with (
        case.owner_session() as owner,
        case.control_session() as control,
        case.observe(),
    ):
        acquired = case.acquire(owner, control, case.inventory(owner))

    with case.control_session() as control:
        review = {
            "target": case.target,
            "receipts_dir": case.journal,
            "fence_intent_receipt_id": acquired["intent_receipt_id"],
            "provider_contract": case.pin,
        }
        with pytest.raises(SequenceProtectionError, match="original fence receipt"):
            build_writer_fence_takeover_plan(control, **review)
        with case.observe():
            plan = build_writer_fence_takeover_plan(control, **review)
            assert plan["observed_connections_allowed"] is False
            receipt = apply_writer_fence_takeover(
                control,
                plan,
                target_connection_factory=case.owner_session,
                receipts_dir=case.journal,
            )
            assert receipt["phase"] == "quarantined"
            assert {
                row["grantee_name"]
                for row in receipt["quarantine_acl"]["entries"]
                if row["privilege_type"] == "CONNECT"
            } == {case.pin["owner"]}
            return receipt


@pytest.mark.parametrize("recover", [False, True], ids=["direct", "after-takeover"])
def test_owner_advance_and_release_restore_runtime_access(observed, recover):
    oid = observed.pin["database_oid"]
    with operator_connection(observed.control, read_only=True) as control:
        original_acl = acl_snapshot(control, oid)
    quarantine = _recover_after_disconnect(observed) if recover else None
    with (
        observed.owner_session() as owner,
        observed.control_session() as control,
        observed.observe(),
    ):
        current = observed.inventory(owner)
        plan = build_sequence_advance_plan(
            current,
            floors=[{"name": "objects_uid_seq", "value": 9, "source": "original"}],
        )
        acquired = observed.acquire(owner, control, current, quarantine)
        assert acquired["operator_role"] == observed.pin["owner"]
        assert acquired["provider_evidence"]["provider_contract"] == observed.pin
        with control.begin():
            assert control_state(control, observed.target)["datallowconn"] is False
        with owner.begin():
            applied = apply_sequence_advance_plan(
                owner,
                plan,
                writer_fence=acquired["fence"],
                receipts_dir=observed.journal,
            )
        committed = record_sequence_advance_outcome(
            applied,
            receipts_dir=observed.journal,
            outcome="committed",
            actor=observed.pin["owner"],
        )
        released = release_database_writer_fence(
            owner,
            acquired,
            control_connection=control,
            result=committed,
            receipts_dir=observed.journal,
        )
        assert released["phase"] == "released"
        assert sequence_next_value(observed.inventory(owner)["sequences"][0]) == 10
        with control.begin():
            assert control_state(control, observed.target)["datallowconn"] is True
            assert acl_snapshot(control, oid) == original_acl
