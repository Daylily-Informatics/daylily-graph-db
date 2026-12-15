"""Exercise the native owner transition on disposable PG16.13 and PG18.6."""

import os
import shutil
import socket
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from daylily_tapdb.backup import eckman_owner, engine
from daylily_tapdb.backup.errors import BackupVerificationError
from daylily_tapdb.identity_inventory import (
    _compare_inventories,
    capture_identity_inventory,
    verify_identity_inventory,
)
from tests.conftest import _postgres_cluster


@pytest.fixture
def source_pg16(tmp_path_factory, monkeypatch):
    directory = os.environ.get("TAPDB_TEST_PG16_BIN")
    if not directory:
        pytest.skip("Set TAPDB_TEST_PG16_BIN to the isolated PostgreSQL 16.13 tools")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    destination_path = os.environ["PATH"]
    with monkeypatch.context() as source:
        source.setenv("PATH", directory + os.pathsep + destination_path)
        source.setenv("TAPDB_TEST_EXPECTED_PG_VERSION", "16.13")
        with contextmanager(_postgres_cluster)(tmp_path_factory, port) as cluster:
            source.setenv("PATH", destination_path)
            yield cluster


def _operator(instance, role):
    admin = create_engine(instance["operator_dsn"], isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            connection.execute(
                text(f'CREATE ROLE "{role}" LOGIN NOSUPERUSER NOBYPASSRLS CREATEDB')
            )
            connection.execute(
                text(f'CREATE DATABASE eckman_tapdb OWNER "{role}" TEMPLATE template0')
            )
    finally:
        admin.dispose()
    return dict(
        engine_type="local",
        user=role,
        host="localhost",
        port=instance["port"],
        database="eckman_tapdb",
        password="",
    )


@contextmanager
def _session(cfg):
    db = create_engine(
        f"postgresql://{cfg['user']}:@localhost:{cfg['port']}/eckman_tapdb",
        isolation_level="REPEATABLE READ",
        poolclass=NullPool,
    )
    try:
        with db.begin() as connection:
            yield connection
    finally:
        db.dispose()


def _capture(instance, cfg, side):
    # These labels exercise the actual comparison contract. All network
    # connections here are exclusively to the two temporary local clusters.
    with _session(cfg) as connection:
        return capture_identity_inventory(
            connection,
            schema_name="eckman_tapdb",
            target=dict(
                engine_type=side,
                host="localhost",
                port=instance["port"],
                database="eckman_tapdb",
                schema_name="eckman_tapdb",
                config_identity=str(instance["config_path"]),
                domain_code="M",
                owner_repo_name="eckman-flow",
            ),
            restore_source_version=160013 if side == "aurora" else None,
        )


def test_real_pg16_owner_move_into_pg18_and_atomic_failure(
    pg_instance, source_pg16, tmp_path, monkeypatch
):
    source = _operator(source_pg16, "eckman_app_operator")
    dest = _operator(pg_instance, "dayhoff")
    with _session(source) as connection:
        connection.exec_driver_sql("""
            CREATE SCHEMA eckman_tapdb;
            CREATE TABLE eckman_tapdb.audit_log (
                uid bigint PRIMARY KEY, note text NOT NULL
            );
            INSERT INTO eckman_tapdb.audit_log VALUES
                (17, 'eckman_app_operator'), (31, 'Retained original row');
            ALTER TABLE eckman_tapdb.audit_log ENABLE ROW LEVEL SECURITY;
            ALTER TABLE eckman_tapdb.audit_log FORCE ROW LEVEL SECURITY;
            CREATE POLICY tapdb_operator_access ON eckman_tapdb.audit_log
                TO eckman_app_operator USING (true) WITH CHECK (true);
            CREATE POLICY visible ON eckman_tapdb.audit_log USING (false);
        """)
    archive = tmp_path / "original.dump"
    dump = engine.build_pg_dump_command(
        source,
        schema_name="eckman_tapdb",
        output_path=archive,
        enable_row_security=True,
    )
    dump[0] = str(Path(os.environ["TAPDB_TEST_PG16_BIN"]) / "pg_dump")
    result = engine.run_command(dump, env=engine.client_env(source))
    assert result.ok, result.stderr
    before = _capture(source_pg16, source, "compose")
    transition = eckman_owner.OwnerTransition(
        before["sha256"], eckman_owner._source_policy_tables(before)
    )
    postdata = engine.run_command(
        engine.build_pg_restore_sql_command(archive, section="post-data")
    )
    assert postdata.ok, postdata.stderr
    assert transition.required_roles(postdata.stdout) == {"dayhoff"}

    def restore(attempt):
        staging = tmp_path / attempt
        staging.mkdir()
        engine.restore_eckman_archive(
            dest,
            database="eckman_tapdb",
            archive_path=Path(shutil.copy(archive, staging)),
            owner_transition=transition,
        )

    with monkeypatch.context() as broken:
        original = eckman_owner.OwnerTransition.policy_ddl
        broken.setattr(
            eckman_owner.OwnerTransition,
            "policy_ddl",
            lambda self: original(self) + "\nSELECT 1/0;",
        )
        with pytest.raises(BackupVerificationError, match="psql failed"):
            restore("aborted")
    with _session(dest) as connection:
        assert connection.scalar(text("SELECT to_regnamespace('eckman_tapdb')")) is None

    restore("accepted")
    after = _capture(pg_instance, dest, "aurora")
    conversion = {
        "schema_version": "tapdb-identity-conversion/v1",
        "target": after["target"],
        "tables": {},
        "added_tables": [],
    }
    assert not verify_identity_inventory(before, after, conversion_manifest=conversion)[
        "ok"
    ]
    result = _compare_inventories(
        before, after, conversion_manifest=conversion, owner_transition=transition
    )
    assert result["ok"], result["violations"]
    assert before["tables"]["audit_log"]["owner"] == "eckman_app_operator"
    with _session(dest) as connection:
        assert connection.execute(
            text("SELECT uid, note FROM eckman_tapdb.audit_log ORDER BY uid")
        ).all() == [(17, "eckman_app_operator"), (31, "Retained original row")]
        roles = connection.execute(
            text(
                "SELECT policyname, roles FROM pg_policies "
                "WHERE schemaname='eckman_tapdb' ORDER BY policyname"
            )
        ).all()
        assert roles == [
            ("tapdb_operator_access", ["dayhoff"]),
            ("visible", ["public"]),
        ]
