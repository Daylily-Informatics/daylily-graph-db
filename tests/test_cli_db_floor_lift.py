"""DB CLI unit coverage for the explicit-target model."""

from __future__ import annotations

import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer
from typer.testing import CliRunner

import daylily_tapdb.cli.db as db_mod
from daylily_tapdb.cli import app
from daylily_tapdb.cli.context import clear_cli_context, set_cli_context

runner = CliRunner()


def _write_config(path: Path, *, safety: str = "confirm_required") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    domain_registry = path.parent / "domain_code_registry.json"
    prefix_registry = path.parent / "prefix_ownership_registry.json"
    domain_registry.write_text(
        '{"version":"0.4.0","domains":{"Z":{"name":"test"}}}\n',
        encoding="utf-8",
    )
    prefix_registry.write_text(
        (
            '{"version":"0.4.0","ownership":{"Z":{'
            '"TPX":{"issuer_app_code":"daylily-tapdb"},'
            '"EDG":{"issuer_app_code":"daylily-tapdb"},'
            '"ADT":{"issuer_app_code":"daylily-tapdb"},'
            '"SYS":{"issuer_app_code":"daylily-tapdb"},'
            '"GVR":{"issuer_app_code":"daylily-tapdb"},'
            '"GSE":{"issuer_app_code":"daylily-tapdb"},'
            '"XRF":{"issuer_app_code":"daylily-tapdb"},'
            '"MSG":{"issuer_app_code":"daylily-tapdb"}}}}\n'
        ),
        encoding="utf-8",
    )
    path.write_text(
        "meta:\n"
        "  config_version: 4\n"
        "  issuance_profile: {version: 1, mode: canonical}\n"
        "  client_id: testclient\n"
        "  database_name: testdb\n"
        "  owner_repo_name: daylily-tapdb\n"
        f"  domain_registry_path: {domain_registry}\n"
        f"  prefix_ownership_registry_path: {prefix_registry}\n"
        "target:\n"
        "  engine_type: local\n"
        "  host: localhost\n"
        "  port: '5533'\n"
        "  ui_port: '8911'\n"
        "  domain_code: Z\n"
        "  user: tapdb\n"
        "  password: ''\n"
        "  tenant_id: 00000000-0000-4000-8000-000000000001\n"
        "  additional_tenant_ids: [00000000-0000-4000-8000-000000000002]\n"
        "  operator:\n"
        "    user: tapdb_operator\n"
        "    password: operator-password\n"
        "    secret_arn: ''\n"
        "    iam_auth: false\n"
        "  database: tapdb_shared\n"
        "  schema_name: tapdb_testdb\n"
        "safety:\n"
        "  safety_tier: shared\n"
        f"  destructive_operations: {safety}\n",
        encoding="utf-8",
    )
    os.chmod(path, 0o600)
    return path


@pytest.fixture(autouse=True)
def _explicit_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg_path = _write_config(tmp_path / "tapdb-config.yaml")
    clear_cli_context()
    set_cli_context(config_path=cfg_path)
    yield cfg_path
    clear_cli_context()


def test_environment_and_config_are_single_target() -> None:
    assert [item.value for item in db_mod.Environment] == ["target"]

    cfg = db_mod._get_db_config(db_mod.Environment.target)

    assert cfg["client_id"] == "testclient"
    assert cfg["database_name"] == "testdb"
    assert cfg["database"] == "tapdb_shared"
    assert cfg["tenant_id"] == "00000000-0000-4000-8000-000000000001"
    assert cfg["additional_tenant_ids"] == ["00000000-0000-4000-8000-000000000002"]
    assert cfg["operator_user"] == "tapdb_operator"
    assert cfg["operator_configured"] is True
    assert db_mod._get_schema_name(db_mod.Environment.target) == "tapdb_testdb"


def test_required_identity_prefixes_are_governance_backed() -> None:
    prefixes = db_mod._required_identity_prefixes(db_mod.Environment.target)

    assert prefixes["generic_template"] == "TPX"
    assert prefixes["generic_instance_lineage"] == "EDG"
    assert prefixes["audit_log"] == "ADT"


def test_identity_prefix_sync_uses_core_authority_in_client_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = db_mod._get_db_config(db_mod.Environment.target)
    cfg["owner_repo_name"] = "client-service"
    seen: dict[str, object] = {}

    class FakeGovernance:
        domain_code = "Z"
        owner_repo_name = "client-service"
        site = registry_revision = None
        require_profile = db_mod.GovernanceContext.require_profile

        def require_prefix(self, prefix: str, *, owner: str) -> None:
            assert owner == "daylily-tapdb"
            seen.setdefault("prefixes", []).append(prefix)  # type: ignore[union-attr]

    def fake_load(**kwargs):
        seen["governance"] = kwargs
        return FakeGovernance()

    monkeypatch.setattr(db_mod, "_get_db_config", lambda env: cfg)
    monkeypatch.setattr(db_mod.GovernanceContext, "load", fake_load)

    class Connection:
        def execute(self, statement):
            seen["sql"] = str(statement)

    @contextmanager
    def operator_connection(config, **kwargs):
        assert config == cfg
        assert kwargs == {"isolation_level": "REPEATABLE READ"}
        yield Connection()

    monkeypatch.setattr(db_mod, "operator_connection", operator_connection)
    monkeypatch.setattr(
        "daylily_tapdb.runtime_principal.grant_proven_runtime_sequences",
        lambda connection, config: seen.update(grants_after_sql="sql" in seen),
    )

    db_mod._sync_identity_prefix_config(cfg)

    governance = seen["governance"]
    assert isinstance(governance, dict)
    assert governance["owner_repo_name"] == "client-service"
    assert set(seen["prefixes"]) == {
        "TPX",
        "EDG",
        "ADT",
        "XRF",
        "GVR",
        "GSE",
        "MSG",
        "SYS",
    }
    assert "'client-service'" in str(seen["sql"])
    assert "'daylily-tapdb'" not in str(seen["sql"])
    assert seen["grants_after_sql"] is True


def test_connection_string_uses_target_database_and_schema_policy() -> None:
    assert (
        db_mod._get_connection_string(db_mod.Environment.target)
        == "postgresql://tapdb@localhost:5533/tapdb_shared"
    )


@pytest.mark.parametrize("grant_failure", [False, True])
def test_seed_provisions_and_grants_in_one_repeatable_read_transaction(
    monkeypatch, tmp_path, grant_failure
):
    events = []
    seed_session = object()

    class Connection:
        from daylily_tapdb.issuance import IssuanceProfile

        issuance_profile = IssuanceProfile.from_mapping(
            {"version": 1, "mode": "canonical"}
        )
        engine = SimpleNamespace(
            update_execution_options=lambda **kwargs: events.append(
                ("isolation", kwargs)
            )
        )

        def __enter__(self):
            return self

        def __exit__(self, *args):
            events.append("dispose")

        @contextmanager
        def session_scope(self, *, commit):
            assert commit is True
            events.append("transaction_context")
            try:
                yield seed_session
            except Exception:
                events.append("rollback")
                raise
            else:
                events.append("commit")

    def provision(session, *args, **kwargs):
        assert session is seed_session
        events.append("provision")
        return SimpleNamespace(inserted=1, updated=0, skipped=0, prefixes_ensured=1)

    def grants(session, cfg):
        assert session is seed_session
        assert cfg["user"] == "tapdb"
        assert cfg["operator_user"] == "tapdb_operator"
        events.append("grants")
        if grant_failure:
            raise ValueError("unproven generator refuses grant")
        return []

    monkeypatch.setattr(
        db_mod, "_tapdb_connection_for_env", lambda *a, **k: Connection()
    )
    monkeypatch.setattr(db_mod, "_seed_operator_schema_exists", lambda cfg: True)
    monkeypatch.setattr(db_mod, "_resolve_seed_config_dirs", lambda *a: [tmp_path])
    monkeypatch.setattr(
        db_mod, "_validate_template_configs", lambda *a, **k: ([{}], [])
    )
    monkeypatch.setattr(db_mod, "_find_duplicate_template_keys", lambda *a: {})
    monkeypatch.setattr(db_mod, "_loader_seed_templates", provision)
    monkeypatch.setattr(db_mod, "_loader_find_tapdb_core_config_dir", lambda: tmp_path)
    monkeypatch.setattr(db_mod, "_log_operation", lambda *a: None)
    monkeypatch.setattr(
        "daylily_tapdb.runtime_principal.grant_proven_runtime_sequences", grants
    )
    if grant_failure:
        with pytest.raises(SystemExit):
            db_mod.db_seed(None, False, True, False)
    else:
        db_mod.db_seed(None, False, True, False)
    assert events == [
        ("isolation", {"isolation_level": "REPEATABLE READ"}),
        "transaction_context",
        "provision",
        "grants",
        "rollback" if grant_failure else "commit",
        "dispose",
    ]
    assert (
        db_mod._get_connection_string(db_mod.Environment.target, database="postgres")
        == "postgresql://tapdb@localhost:5533/postgres"
    )


def test_seed_preflight_checks_schema_with_exact_read_only_operator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = db_mod._get_db_config(db_mod.Environment.target)
    calls: list[object] = []

    class OperatorConnection:
        def execute(self, query, params):
            calls.append((str(query), params))
            return SimpleNamespace(scalar_one=lambda: True)

    connection = OperatorConnection()

    @contextmanager
    def checked_operator(actual_cfg, *, read_only):
        assert actual_cfg is cfg
        assert read_only is True
        calls.append("operator connection")
        yield connection

    monkeypatch.setattr(db_mod, "operator_connection", checked_operator)
    monkeypatch.setattr(
        db_mod,
        "assert_operator_role",
        lambda actual_connection, *, schema_name, operator_user: calls.append(
            (actual_connection, schema_name, operator_user)
        ),
    )

    assert db_mod._seed_operator_schema_exists(cfg) is True
    assert calls[0] == "operator connection"
    assert calls[1][1] == {"schema_name": cfg["schema_name"]}
    assert calls[2] == (connection, cfg["schema_name"], cfg["operator_user"])


def test_seed_preflight_transport_failure_is_not_reported_as_missing_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    errors: list[str] = []
    monkeypatch.setattr(db_mod, "_resolve_seed_config_dirs", lambda path: [tmp_path])
    monkeypatch.setattr(
        db_mod,
        "_seed_operator_schema_exists",
        lambda cfg: (_ for _ in ()).throw(OSError("transport unavailable")),
    )
    monkeypatch.setattr(db_mod.ccyo_out, "error", errors.append)

    with pytest.raises(SystemExit):
        db_mod.db_seed(tmp_path, False, True, True)

    assert len(errors) == 1
    assert "Operator seed preflight" in errors[0]
    assert "OSError" in errors[0]
    assert "does not exist" not in errors[0]


def test_destructive_confirmation_uses_resolved_target_label() -> None:
    cfg = db_mod._get_db_config(db_mod.Environment.target)
    label = "testclient/testdb/tapdb_testdb@tapdb_shared"

    with pytest.raises(typer.Exit):
        db_mod._require_destructive_confirmation(
            cfg, operation="delete database", confirm_target=None
        )

    db_mod._require_destructive_confirmation(
        cfg, operation="delete database", confirm_target=label
    )

    cfg["destructive_operations"] = "blocked"
    with pytest.raises(RuntimeError, match="blocked"):
        db_mod._require_destructive_confirmation(
            cfg, operation="delete database", confirm_target=label
        )

    cfg["destructive_operations"] = "allowed"
    db_mod._require_destructive_confirmation(
        cfg, operation="delete database", confirm_target=None
    )


def test_db_schema_apply_uses_explicit_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _explicit_target: Path
) -> None:
    calls: list[tuple[str, object]] = []

    schema_file = tmp_path / "schema.sql"
    schema_file.write_text("SELECT 1;\n", encoding="utf-8")
    (tmp_path / "rls.sql").write_text("SELECT 2;\n", encoding="utf-8")

    monkeypatch.setattr(db_mod, "_ensure_dirs", lambda: None)
    for asset in ("runtime_identity_authorization.sql", "object_reference_access.sql"):
        (tmp_path / asset).write_text("SELECT 3;", encoding="utf-8")
    monkeypatch.setattr(db_mod, "_find_schema_file", lambda: schema_file)
    monkeypatch.setattr(
        db_mod, "_ensure_schema_exists", lambda env: calls.append(("ensure", env))
    )
    monkeypatch.setattr(db_mod, "_seed_operator_schema_exists", lambda env: False)
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "boot.sql").write_text("SELECT 4;")
    monkeypatch.setattr(db_mod, "_log_operation", lambda *args, **kwargs: None)
    statements = []

    class Operator:
        def execute(self, statement):
            statements.append(str(statement))

        def exec_driver_sql(self, statement, *, execution_options):
            assert execution_options == {"no_parameters": True}
            statements.append(statement)

    @contextmanager
    def transaction(cfg, *, isolation_level):
        assert isolation_level == "REPEATABLE READ"
        calls.append(("sync", cfg["config_path"]))
        yield Operator()

    monkeypatch.setattr(db_mod, "operator_connection", transaction)
    monkeypatch.setattr(
        "daylily_tapdb.runtime_principal.grant_proven_runtime_sequences",
        lambda connection, cfg: statements.append("grant_sequences"),
    )
    db_mod.db_schema_apply(reinitialize=False)

    assert calls == [
        ("ensure", db_mod.Environment.target),
        ("sync", str(_explicit_target)),
    ]
    context, defaults, schema_sql = statements[:3]
    assert str(_explicit_target) in context
    assert "Global or PUBLIC default privileges conflict" in defaults
    assert "REVOKE ALL ON TABLES" in defaults
    assert "REVOKE ALL ON SEQUENCES" in defaults
    assert "INSERT INTO _tapdb_migrations (filename) VALUES ('boot.sql')" in schema_sql
    assert "COMMIT;" not in schema_sql
    scope_sql = "INSERT INTO tapdb_runtime_principal_scope"
    connect_sql = 'GRANT CONNECT ON DATABASE "tapdb_shared" TO "tapdb"'
    assert scope_sql not in schema_sql and connect_sql not in schema_sql
    assert 'REVOKE CREATE ON SCHEMA "tapdb_testdb" FROM PUBLIC' in schema_sql
    binding = "\n".join(statements)
    assert (
        binding.index("Existing native issuance profile conflicts")
        < binding.index(scope_sql)
        < binding.index(connect_sql)
        < binding.index("grant_sequences")
    )
    assert 'REVOKE CREATE ON SCHEMA "tapdb_testdb" FROM "tapdb"' in schema_sql
    assert "pg_catalog.has_schema_privilege" in schema_sql
    assert "REVOKE CREATE ON DATABASE" not in schema_sql
    assert "set_config('session.current_config_identity', 'tapdb_testdb'" not in (
        schema_sql
    )


@pytest.mark.parametrize(
    ("schema_name", "runtime_user"),
    [("", "tapdb"), ("tapdb_testdb", "")],
)
def test_runtime_schema_create_guard_requires_exact_scope(
    schema_name: str,
    runtime_user: str,
) -> None:
    with pytest.raises(ValueError, match="requires schema and role"):
        db_mod._runtime_schema_create_guard_sql(schema_name, runtime_user)


def test_db_status_uses_explicit_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db_mod, "_check_db_exists", lambda env, db: True)
    monkeypatch.setattr(db_mod, "_schema_exists", lambda env: True)
    monkeypatch.setattr(
        db_mod, "_get_table_counts", lambda env: {"generic_template": 1}
    )

    db_mod.db_status()


def test_db_delete_old_env_argument_is_rejected() -> None:
    result = runner.invoke(app, ["db", "delete", "prod", "--confirm-target", "x"])

    assert result.exit_code == 2
    assert "unexpected extra argument" in result.output.lower()


def test_tapdb_connection_for_env_passes_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    class FakeConnection:
        def __init__(self, **kwargs):
            seen.update(kwargs)

    monkeypatch.setattr(db_mod, "TAPDBConnection", FakeConnection)

    conn = db_mod._tapdb_connection_for_env(
        db_mod.Environment.target,
        app_username="tester",
    )

    assert isinstance(conn, FakeConnection)
    assert seen["schema_name"] == "tapdb_testdb"
    assert seen["db_name"] == "tapdb_shared"
    assert seen["app_username"] == "tester"
    assert seen["tenant_id"] == "00000000-0000-4000-8000-000000000001"
    assert seen["additional_tenant_ids"] == ("00000000-0000-4000-8000-000000000002",)
    assert seen["echo_sql"] is False


def test_template_seed_scope_is_only_for_the_operator(monkeypatch):
    monkeypatch.setattr(db_mod, "TAPDBConnection", lambda **kwargs: kwargs)
    cfg = db_mod._tapdb_connection_for_env(
        db_mod.Environment.target,
        app_username="tapdb_template_seed",
        connection_role="operator",
        global_template_seed=True,
    )
    assert cfg["tenant_id"] is None
    assert cfg["additional_tenant_ids"] == ()
    assert not cfg["allow_global_rows"]
    with pytest.raises(ValueError, match="requires the operator"):
        db_mod._tapdb_connection_for_env(
            db_mod.Environment.target,
            app_username="tapdb_template_seed",
            global_template_seed=True,
        )


def test_operator_connection_uses_distinct_credentials_and_privilege_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    class FakeConnection:
        def __init__(self, **kwargs):
            seen.update(kwargs)

    monkeypatch.setattr(db_mod, "TAPDBConnection", FakeConnection)

    db_mod._tapdb_connection_for_env(
        db_mod.Environment.target,
        app_username="migration:test",
        connection_role="operator",
    )

    assert seen["db_user"] == "tapdb_operator"
    assert seen["db_pass"] == "operator-password"
    assert seen["connection_role"] == "operator"
    cfg = db_mod._get_db_config(db_mod.Environment.target)
    assert db_mod._operator_role_assertion_sql(
        schema_name="tapdb_testdb", cfg=cfg
    ) in db_mod._set_operator_context_sql("tapdb_testdb", cfg)


def test_runtime_psql_context_uses_fixed_config_tenant() -> None:
    sql = db_mod._set_runtime_context_sql(
        "tapdb_testdb", db_mod._get_db_config(db_mod.Environment.target)
    )

    assert (
        "SET session.current_tenant_id = '00000000-0000-4000-8000-000000000001'" in sql
    )
    assert "SET session.allow_global_rows = 'false'" in sql


def test_run_psql_strips_ambient_libpq_and_tapdb_targeting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["env"] = kwargs["env"]
        return subprocess.CompletedProcess(command, 0, "1\n", "")

    for key in ("PGHOSTADDR", "PGPORT", "PGOPTIONS", "PGSERVICE", "TAPDB_CONFIG"):
        monkeypatch.setenv(key, "ambient-override")
    monkeypatch.setattr(db_mod.subprocess, "run", fake_run)

    assert db_mod._run_psql(db_mod.Environment.target, sql="SELECT 1") == (True, "1")
    child_env = captured["env"]
    assert isinstance(child_env, dict)
    assert not any(key.startswith(("PG", "TAPDB_")) for key in child_env)
    assert captured["command"][captured["command"].index("-h") + 1] == "localhost"


def test_create_default_admin_skips_without_insecure_flag() -> None:
    assert (
        db_mod._create_default_admin(
            db_mod.Environment.target, insecure_dev_defaults=False
        )
        is False
    )


def test_bootstrap_run_migrations_only_verifies_packaged_baseline(
    monkeypatch: pytest.MonkeyPatch, _explicit_target: Path
) -> None:
    import json

    schema_root = db_mod._find_schema_root(required_subpath=Path("migrations"))
    filenames = sorted(item.name for item in (schema_root / "migrations").glob("*.sql"))
    calls = []
    monkeypatch.setattr(
        db_mod, "db_migrate", lambda **kwargs: pytest.fail("must not apply")
    )

    def read_baseline(env, **kwargs):
        calls.append(kwargs)
        return True, json.dumps(filenames)

    monkeypatch.setattr(db_mod, "_run_psql", read_baseline)
    db_mod.run_migrations(env=db_mod.Environment.target, dry_run=False)
    assert len(calls) == 1
    assert calls[0]["sql"].startswith("SELECT ")
    assert calls[0]["connection_role"] == "operator"


def test_bootstrap_run_migrations_refuses_unfenced_pending_migrations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        db_mod, "db_migrate", lambda **kwargs: pytest.fail("must not apply")
    )
    monkeypatch.setattr(db_mod, "_run_psql", lambda *args, **kwargs: (True, "[]"))
    with pytest.raises(RuntimeError, match="explicit writer fence"):
        db_mod.run_migrations(env=db_mod.Environment.target, dry_run=False)


def test_bootstrap_receipt_paths_preserve_partial_attempt_and_advance_ordinal(
    _explicit_target: Path,
) -> None:
    runtime_dir = (
        _explicit_target.resolve().parent / "runtime" / "migrations" / "receipts"
    )
    runtime_dir.mkdir(parents=True)
    (runtime_dir / "bootstrap-migrate-000001-preflight.json").write_text(
        "{}\n", encoding="utf-8"
    )

    preflight, result = db_mod._next_bootstrap_migration_receipt_paths()

    assert preflight.name == "bootstrap-migrate-000002-preflight.json"
    assert result.name == "bootstrap-migrate-000002-result.json"


def test_seed_loader_failure_propagates_as_process_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    template = {
        "category": "generic",
        "type": "failure",
        "subtype": "fixture",
        "version": "1.0",
        "name": "Failure fixture",
    }

    class FakeConnection:
        from daylily_tapdb.issuance import IssuanceProfile

        issuance_profile = IssuanceProfile.from_mapping(
            {"version": 1, "mode": "canonical"}
        )
        engine = SimpleNamespace(update_execution_options=lambda **kwargs: None)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

        @contextmanager
        def session_scope(self, *, commit: bool):
            assert commit is True
            yield object()

    monkeypatch.setattr(
        db_mod, "_resolve_seed_config_dirs", lambda config_path: [tmp_path]
    )
    monkeypatch.setattr(db_mod, "_seed_operator_schema_exists", lambda cfg: True)
    monkeypatch.setattr(
        db_mod,
        "_validate_template_configs",
        lambda directories, strict, issuance_profile: ([template], []),
    )
    monkeypatch.setattr(db_mod, "_find_duplicate_template_keys", lambda rows: {})
    monkeypatch.setattr(
        db_mod, "_tapdb_connection_for_env", lambda *args, **kwargs: FakeConnection()
    )
    monkeypatch.setattr(db_mod, "_loader_find_tapdb_core_config_dir", lambda: tmp_path)

    def fail_seed(*args, **kwargs):
        raise ValueError("missing governed seed prefix")

    monkeypatch.setattr(db_mod, "_loader_seed_templates", fail_seed)

    with pytest.raises(SystemExit) as raised:
        db_mod.seed_templates(
            env=db_mod.Environment.target,
            config_path=None,
            include_workflow=False,
            skip_existing=True,
            dry_run=False,
        )

    assert raised.value.code == 1
