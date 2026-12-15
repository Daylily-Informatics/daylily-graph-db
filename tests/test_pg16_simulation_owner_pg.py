"""Real owner-policy relocation on two disposable, loopback-only clusters."""

import os
import shutil
import socket
import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from daylily_tapdb.backup import engine, simulation_owner
from daylily_tapdb.backup.errors import BackupVerificationError
from daylily_tapdb.identity_inventory import (
    _compare_inventories,
    capture_identity_inventory,
    verify_identity_inventory,
)
from tests.conftest import _postgres_cluster


@contextmanager
def _isolated_cluster(tmp_path_factory, monkeypatch, version, binaries):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    with monkeypatch.context() as selected:
        original = os.environ["PATH"]
        selected.setenv("PATH", str(binaries) + os.pathsep + original)
        selected.setenv("TAPDB_TEST_EXPECTED_PG_VERSION", version)
        with contextmanager(_postgres_cluster)(tmp_path_factory, port) as cluster:
            selected.setenv("PATH", original)
            yield cluster


@pytest.fixture
def simulator_clusters(tmp_path_factory, monkeypatch):
    source = os.environ.get("TAPDB_TEST_PG16_16_BIN")
    if not source:
        pytest.skip("Set TAPDB_TEST_PG16_16_BIN to the isolated PostgreSQL 16.16 tools")
    destination = shutil.which("pg_ctl")
    if not destination:
        pytest.skip("Select PostgreSQL 18.6 tools on PATH")
    with (
        _isolated_cluster(tmp_path_factory, monkeypatch, "16.16", source) as old,
        _isolated_cluster(
            tmp_path_factory, monkeypatch, "18.6", Path(destination).parent
        ) as new,
    ):
        yield old, new


def _operator(instance, role):
    connect = [
        "-h",
        "localhost",
        "-p",
        str(instance["port"]),
        "-U",
        instance["operator_user"],
    ]
    for command in (
        [
            "createuser",
            *connect,
            "--no-superuser",
            "--createdb",
            "--no-createrole",
            role,
        ],
        [
            "createdb",
            *connect,
            "--owner",
            role,
            "--template",
            "template0",
            "tapdb_simulation",
        ],
    ):
        subprocess.run(
            command,
            check=True,
            env=engine.sanitized_libpq_environment(),
            capture_output=True,
        )
    return dict(
        engine_type="local",
        user=role,
        host="localhost",
        port=instance["port"],
        database="tapdb_simulation",
        password="",
    )


@contextmanager
def _session(cfg):
    db = create_engine(
        f"postgresql://{cfg['user']}:@localhost:{cfg['port']}/tapdb_simulation",
        isolation_level="REPEATABLE READ",
        poolclass=NullPool,
    )
    try:
        with db.begin() as connection:
            yield connection
    finally:
        db.dispose()


def _capture(instance, cfg, side):
    # The destination label exercises the cross-engine comparison contract.
    # Both connections are restricted to this test's temporary loopback ports.
    with _session(cfg) as session:
        return capture_identity_inventory(
            session,
            schema_name="zebra_simulation",
            target=dict(
                engine_type=side,
                host="localhost",
                port=instance["port"],
                database="tapdb_simulation",
                schema_name="zebra_simulation",
                config_identity=str(instance["config_path"]),
                domain_code="Z",
                owner_repo_name="zebra-day",
            ),
            restore_source_version=160016 if side == "aurora" else None,
        )


def test_import_rolls_back_atomically_then_preserves_simulator_history(
    simulator_clusters, tmp_path, monkeypatch
):
    old, new = simulator_clusters
    source = _operator(old, "simulation_owner")
    target = _operator(new, "dayhoff")
    with _session(source) as session:
        session.exec_driver_sql("""
            CREATE SCHEMA zebra_simulation;
            CREATE TABLE zebra_simulation.audit_log (
                uid bigint PRIMARY KEY, note text NOT NULL
            );
            INSERT INTO zebra_simulation.audit_log VALUES
                (17, 'simulation_owner'), (31, 'Retained original row');
            ALTER TABLE zebra_simulation.audit_log ENABLE ROW LEVEL SECURITY;
            ALTER TABLE zebra_simulation.audit_log FORCE ROW LEVEL SECURITY;
            CREATE POLICY tapdb_operator_access ON zebra_simulation.audit_log
                TO simulation_owner USING (true) WITH CHECK (true);
            CREATE POLICY visible ON zebra_simulation.audit_log USING (false);
        """)
    archive = tmp_path / "simulator.dump"
    dump = engine.build_pg_dump_command(
        source,
        schema_name="zebra_simulation",
        output_path=archive,
        enable_row_security=True,
    )
    dump[0] = str(Path(os.environ["TAPDB_TEST_PG16_16_BIN"]) / "pg_dump")
    result = engine.run_command(dump, env=engine.client_env(source))
    assert result.ok, result.stderr
    before = _capture(old, source, "local")
    transition = simulation_owner.OwnerTransition(
        before["sha256"], simulation_owner._source_policy_tables(before)
    )
    postdata = engine.run_command(
        engine.build_pg_restore_sql_command(archive, section="post-data")
    )
    assert postdata.ok, postdata.stderr
    assert transition.required_roles(postdata.stdout) == {"dayhoff"}

    def restore(attempt):
        staging = tmp_path / attempt
        staging.mkdir()
        engine.restore_simulation_archive(
            target,
            database="tapdb_simulation",
            archive_path=Path(shutil.copy(archive, staging)),
            owner_transition=transition,
        )

    with monkeypatch.context() as failure:
        original = simulation_owner.OwnerTransition.policy_ddl
        failure.setattr(
            simulation_owner.OwnerTransition,
            "policy_ddl",
            lambda self: original(self) + "\nSELECT 1/0;",
        )
        with pytest.raises(BackupVerificationError, match="psql failed"):
            restore("aborted")
    with _session(target) as session:
        assert (
            session.scalar(text("SELECT to_regnamespace('zebra_simulation')")) is None
        )

    restore("accepted")
    after = _capture(new, target, "aurora")
    conversion = {
        "schema_version": "tapdb-identity-conversion/v1",
        "target": after["target"],
        "tables": {},
        "added_tables": [],
    }
    assert not verify_identity_inventory(before, after, conversion_manifest=conversion)[
        "ok"
    ]
    compared = _compare_inventories(
        before, after, conversion_manifest=conversion, owner_transition=transition
    )
    assert compared["ok"], compared["violations"]
    assert before["tables"]["audit_log"]["owner"] == "simulation_owner"
    assert after["tables"]["audit_log"]["owner"] == "dayhoff"
    with _session(target) as session:
        assert session.execute(
            text("SELECT uid, note FROM zebra_simulation.audit_log ORDER BY uid")
        ).all() == [(17, "simulation_owner"), (31, "Retained original row")]
        assert session.execute(
            text(
                "SELECT policyname, roles FROM pg_policies "
                "WHERE schemaname='zebra_simulation' ORDER BY policyname"
            )
        ).all() == [
            ("tapdb_operator_access", ["dayhoff"]),
            ("visible", ["public"]),
        ]
