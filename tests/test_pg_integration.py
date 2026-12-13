"""Integration tests against a real ephemeral PostgreSQL instance.

The module owns one database on the session's isolated PostgreSQL cluster.
Native bootstrap makes each command independent of pytest collection order.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text
from typer.testing import CliRunner

import daylily_tapdb.cli as cli_mod
from daylily_tapdb.cli import app
from daylily_tapdb.cli.context import clear_cli_context, set_cli_context

runner = CliRunner()


def _conn_kwargs(**overrides):
    values = {
        "db_user": "tapdb",
        "app_username": "pytest",
        "domain_code": "Z",
        "owner_repo_name": "daylily-tapdb",
        "issuance_profile": {"version": 1, "mode": "canonical"},
        "echo_sql": False,
        "engine_type": "local",
    }
    values.update(overrides)
    return values


@pytest.fixture(scope="module")
def pg_instance(pg_instance, tmp_path_factory):
    from tests.postgres_fences import disposable_postgres_target

    target = disposable_postgres_target(
        pg_instance, tmp_path_factory.mktemp("integration")
    )
    clear_cli_context()
    set_cli_context(
        client_id="testclient",
        database_name="testdb",
        config_path=target["config_path"],
    )
    try:
        for args in (["db", "schema", "apply"], ["db", "data", "seed"]):
            result = runner.invoke(app, args)
            assert result.exit_code == 0, result.output
    finally:
        clear_cli_context()
    return target


@pytest.fixture(autouse=True)
def _set_context(pg_instance, monkeypatch):
    """Wire up CLI context to point at the ephemeral PG cluster."""
    info = pg_instance
    monkeypatch.setenv("HOME", str(info["base"]))
    clear_cli_context()
    set_cli_context(
        client_id="testclient",
        database_name="testdb",
        config_path=info["config_path"],
    )
    monkeypatch.setattr(cli_mod, "PID_FILE", info["base"] / "ui.pid")
    monkeypatch.setattr(cli_mod, "LOG_FILE", info["base"] / "ui.log")
    yield
    clear_cli_context()


# ────────────────────────────────────────────────────────────────────
# Basic connectivity
# ────────────────────────────────────────────────────────────────────


class TestPgConnectivity:
    def test_engine_connects(self, pg_instance, request):
        engine = create_engine(pg_instance["dsn"])
        request.addfinalizer(engine.dispose)
        with engine.connect() as conn:
            result = conn.execute(text("SELECT 1")).scalar()
            assert result == 1

    def test_pg_status(self, pg_instance):
        result = runner.invoke(app, ["pg", "status"])
        assert result.exit_code == 0, result.output
        assert "Local PostgreSQL is running" in result.output
        assert str(pg_instance["port"]) in result.output


# ────────────────────────────────────────────────────────────────────
# Schema apply
# ────────────────────────────────────────────────────────────────────


class TestSchemaApply:
    def test_db_schema_apply(self, pg_instance):
        """Reapply the current schema to an already seeded installation."""
        result = runner.invoke(app, ["db", "schema", "apply"])
        assert result.exit_code == 0, result.output

    def test_tables_created(self, pg_instance, request):
        """Verify core tables exist after schema apply."""
        engine = create_engine(pg_instance["dsn"])
        request.addfinalizer(engine.dispose)
        with engine.connect() as conn:
            tables = (
                conn.execute(
                    text(
                        "SELECT tablename FROM pg_tables "
                        "WHERE schemaname = :schema_name "
                        "ORDER BY tablename"
                    ),
                    {"schema_name": pg_instance["schema_name"]},
                )
                .scalars()
                .all()
            )
        assert "generic_template" in tables
        assert "generic_instance" in tables

    def test_failed_binding_rolls_back_fresh_ddl_and_retry_records_baseline(
        self, pg_instance, tmp_path, monkeypatch, request
    ):
        from daylily_tapdb import runtime_principal
        from daylily_tapdb.cli import db
        from tests.postgres_fences import disposable_postgres_target

        target = disposable_postgres_target(pg_instance, tmp_path)
        set_cli_context(
            client_id="testclient",
            database_name="testdb",
            config_path=target["config_path"],
        )
        engine = create_engine(target["operator_dsn"])
        request.addfinalizer(engine.dispose)
        schema = target["schema_name"]

        def fail_grant(connection, cfg):
            assert (
                connection.execute(
                    text("SELECT count(*) FROM _tapdb_migrations")
                ).scalar_one()
                > 0
            )
            raise RuntimeError("runtime sequence grant refused")

        with monkeypatch.context() as patch:
            patch.setattr(
                runtime_principal, "grant_proven_runtime_sequences", fail_grant
            )
            result = runner.invoke(app, ["db", "schema", "apply"])
            assert result.exit_code == 1, result.output
            assert "runtime sequence grant refused" in result.output
        with engine.connect() as connection:
            for table in ("generic_template", "_tapdb_migrations"):
                assert (
                    connection.execute(
                        text("SELECT to_regclass(:table)"),
                        {"table": f"{schema}.{table}"},
                    ).scalar_one()
                    is None
                )

        retry = runner.invoke(app, ["db", "schema", "apply"])
        assert retry.exit_code == 0, retry.output
        db.run_migrations(env=db.Environment.target, dry_run=False)


# ────────────────────────────────────────────────────────────────────
# Schema status / migrations
# ────────────────────────────────────────────────────────────────────


class TestSchemaStatus:
    def test_db_schema_status(self, pg_instance):
        result = runner.invoke(app, ["db", "schema", "status"])
        assert result.exit_code == 0, result.output
        assert "Schema objects: installed" in result.output


# ────────────────────────────────────────────────────────────────────
# DB create (already exists) / delete / recreate cycle
# ────────────────────────────────────────────────────────────────────


class TestDbLifecycle:
    def test_db_create_already_exists(self, pg_instance):
        """db create should handle 'already exists' gracefully."""
        result = runner.invoke(app, ["db", "create"])
        assert result.exit_code == 0, result.output
        assert "already exists" in result.output

    def test_db_config_validate(self, pg_instance):
        result = runner.invoke(app, ["db", "config", "validate"])
        assert result.exit_code == 0, result.output


# ────────────────────────────────────────────────────────────────────
# Data seed
# ────────────────────────────────────────────────────────────────────


class TestDataSeed:
    def test_db_data_seed(self, pg_instance):
        """Re-seeding a populated database must honor the explicit skip option."""
        result = runner.invoke(app, ["db", "data", "seed", "--skip-existing"])
        assert result.exit_code == 0, result.output


# ────────────────────────────────────────────────────────────────────
# SQLAlchemy-level: connection module, sequences, lineage
# ────────────────────────────────────────────────────────────────────


class TestConnectionModule:
    def test_tapdb_connection(self, pg_instance):
        from daylily_tapdb.connection import TAPDBConnection

        info = pg_instance
        conn_obj = TAPDBConnection(
            **_conn_kwargs(
                db_url=info["dsn"],
                schema_name=info["schema_name"],
                config_identity=str(info["config_path"]),
                allow_global_rows=True,
            )
        )
        with conn_obj as c:
            with c.session_scope(commit=False) as session:
                val = session.execute(text("SELECT current_database()")).scalar()
                assert val == info["database"]

    def test_session_scope_commit(self, pg_instance):
        """Verify commit path works with SET LOCAL for audit logging."""
        from daylily_tapdb.connection import TAPDBConnection

        conn_obj = TAPDBConnection(
            **_conn_kwargs(
                db_url=pg_instance["dsn"],
                schema_name=pg_instance["schema_name"],
                config_identity=str(pg_instance["config_path"]),
                allow_global_rows=True,
            )
        )
        with conn_obj as c:
            with c.session_scope(commit=True) as session:
                session.execute(text("SELECT 1"))


class TestRuntimeSchemaCreateGuard:
    def test_runtime_dml_works_but_managed_schema_create_fails(self, pg_instance):
        """Schema apply preserves DML but blocks raw runtime table creation."""
        import psycopg2

        from daylily_tapdb.connection import TAPDBConnection

        applied = runner.invoke(app, ["db", "schema", "apply"])
        assert applied.exit_code == 0, applied.output

        runtime = TAPDBConnection(
            **_conn_kwargs(
                db_url=pg_instance["dsn"],
                schema_name=pg_instance["schema_name"],
                config_identity=str(pg_instance["config_path"]),
                allow_global_rows=True,
            )
        )
        with runtime as connection:
            with connection.session_scope(commit=True) as session:
                result = session.execute(
                    text("UPDATE generic_instance SET name = name WHERE FALSE")
                )
                assert result.rowcount == 0

        raw = psycopg2.connect(pg_instance["dsn"])
        try:
            with raw.cursor() as cursor:
                with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                    cursor.execute(
                        f'CREATE TABLE IF NOT EXISTS "{pg_instance["schema_name"]}".'
                        "runtime_ddl_guard_probe (value integer)"
                    )
            raw.rollback()
        finally:
            raw.close()

        operator = create_engine(pg_instance["operator_dsn"])
        try:
            with operator.connect() as connection:
                assert (
                    connection.execute(
                        text("SELECT to_regclass(:qualified_name)"),
                        {
                            "qualified_name": (
                                f"{pg_instance['schema_name']}.runtime_ddl_guard_probe"
                            )
                        },
                    ).scalar_one()
                    is None
                )
        finally:
            operator.dispose()


# ────────────────────────────────────────────────────────────────────
# Schema migration
# ────────────────────────────────────────────────────────────────────


class TestSchemaMigrate:
    def test_db_schema_migrate(self, pg_instance, tmp_path):
        receipt = (tmp_path / "migration-preflight.json").resolve()
        result = runner.invoke(
            app,
            [
                "db",
                "schema",
                "migrate",
                "--dry-run",
                "--receipt",
                str(receipt),
            ],
        )
        assert result.exit_code == 0, result.output


# ────────────────────────────────────────────────────────────────────
# Additional CLI db commands
# ────────────────────────────────────────────────────────────────────


class TestDbCommands:
    def test_db_schema_help(self, pg_instance):
        result = runner.invoke(app, ["db", "schema", "--help"])
        assert result.exit_code == 0

    def test_db_data_help(self, pg_instance):
        result = runner.invoke(app, ["db", "data", "--help"])
        assert result.exit_code == 0

    def test_info_with_real_db(self, pg_instance):
        result = runner.invoke(app, ["info"])
        assert result.exit_code == 0
        assert "Version" in result.output or "version" in result.output

    def test_info_json_with_real_db(self, pg_instance):
        result = runner.invoke(app, ["info", "--json"])
        assert result.exit_code == 0
        import json

        payload = json.loads(result.output)
        assert "version" in payload["package"]


# ────────────────────────────────────────────────────────────────────
# ORM-level: templates, instances, lineage (requires schema+seed)
# ────────────────────────────────────────────────────────────────────


class TestORMOperations:
    def _engine(self, pg_instance, request):
        engine = create_engine(
            pg_instance["dsn"],
            connect_args={
                "options": f"-csearch_path={pg_instance['schema_name']}",
            },
        )
        request.addfinalizer(engine.dispose)
        return engine

    @staticmethod
    def _install_context(conn, pg_instance) -> None:
        for name, value in (
            ("session.current_config_identity", str(pg_instance["config_path"])),
            ("session.current_schema_name", pg_instance["schema_name"]),
            ("session.current_domain_code", "Z"),
            ("session.current_owner_repo_name", "daylily-tapdb"),
            ("session.current_tenant_id", ""),
            ("session.current_username", "pytest-pg-integration"),
            ("session.allow_global_rows", "false"),
        ):
            conn.execute(
                text("SELECT set_config(:name, :value, true)"),
                {"name": name, "value": value},
            )

    def test_query_templates(self, pg_instance, request):
        """Verify seeded templates are queryable."""
        engine = self._engine(pg_instance, request)
        with engine.connect() as conn:
            self._install_context(conn, pg_instance)
            rows = conn.execute(
                text("SELECT uid, category, type FROM generic_template LIMIT 5")
            ).fetchall()
            assert rows
            assert rows[0][0] is not None  # uid
            assert rows[0][1] is not None  # category

    def test_query_instances(self, pg_instance, request):
        """Verify generic_instance table is accessible."""
        engine = self._engine(pg_instance, request)
        with engine.connect() as conn:
            self._install_context(conn, pg_instance)
            rows = conn.execute(
                text("SELECT uid, euid FROM generic_instance LIMIT 5")
            ).fetchall()
            assert isinstance(rows, list)

    def test_query_lineage(self, pg_instance, request):
        """Verify lineage table exists and is queryable."""
        engine = self._engine(pg_instance, request)
        with engine.connect() as conn:
            self._install_context(conn, pg_instance)
            rows = conn.execute(
                text("SELECT uid FROM generic_instance_lineage LIMIT 5")
            ).fetchall()
            assert isinstance(rows, list)

    def test_query_audit_log(self, pg_instance, request):
        """Verify audit_log table exists and is queryable."""
        engine = self._engine(pg_instance, request)
        with engine.connect() as conn:
            self._install_context(conn, pg_instance)
            rows = conn.execute(text("SELECT uid FROM audit_log LIMIT 5")).fetchall()
            assert isinstance(rows, list)

    def test_query_outbox(self, pg_instance, request):
        """Verify outbox_event table exists and is queryable."""
        engine = self._engine(pg_instance, request)
        with engine.connect() as conn:
            self._install_context(conn, pg_instance)
            rows = conn.execute(text("SELECT id FROM outbox_event LIMIT 5")).fetchall()
            assert isinstance(rows, list)

    def test_sequence_operations(self, pg_instance, request):
        """Test sequence functions against real DB."""
        engine = self._engine(pg_instance, request)
        with engine.connect() as conn:
            seqs = (
                conn.execute(
                    text(
                        "SELECT sequencename FROM pg_sequences "
                        "WHERE schemaname = :schema_name"
                    ),
                    {"schema_name": pg_instance["schema_name"]},
                )
                .scalars()
                .all()
            )
            assert "generic_instance_uid_seq" in seqs
