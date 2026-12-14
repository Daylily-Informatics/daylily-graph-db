"""Resource settings and request scope across pool checkouts."""

import json
from dataclasses import asdict, replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml
from sqlalchemy import text

from daylily_tapdb import ExecutionConfig, PostgreSQLTuning, TAPDBConnection
from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.performance import engine_options, runtime_options
from daylily_tapdb.security_context import (
    Attribution,
    TapdbTransactionContext,
    apply_transaction_context,
)
from tests.test_independent_reads import bound_objects as bound_objects
from tests.test_runtime_principal_pg import principal_database as principal_database


@pytest.mark.parametrize(
    "values",
    [
        {"work_mem_kb": 63},
        {"work_mem_kb": True},
        {"max_parallel_workers_per_gather": -1},
        {"max_parallel_workers_per_gather": "1"},
        {"role": "operator"},
        {"work_mem_kb": None},
        ["work_mem_kb"],
    ],
)
def test_only_explicit_resource_parameters(values):
    with pytest.raises(ValueError):
        PostgreSQLTuning.from_mapping(values)


def test_resource_limits_are_typed_and_scoped():
    assert engine_options() == {}
    assert engine_options(PostgreSQLTuning()) == {}
    assert engine_options(PostgreSQLTuning(8192, 0), 0) == {
        "query_cache_size": 0,
        "connect_args": {
            "options": "-cwork_mem=8192kB -cmax_parallel_workers_per_gather=0"
        },
    }
    for val in (-1, True, "1"):
        with pytest.raises(ValueError, match="query_cache_size"):
            engine_options(query_cache_size=val)
    with pytest.raises(ValueError, match="PostgreSQLTuning"):
        engine_options({"role": "operator"})
    with pytest.raises(ValueError, match="PostgreSQLTuning"):
        apply_transaction_context(
            SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
            TapdbTransactionContext(
                "/tmp/scope", "runtime", "Z", "service", None, "test"
            ),
            tuning="bad",
        )


def test_targets_expose_typed_options(pg_instance, tmp_path):
    original = pg_instance["config_path"]
    cfg = yaml.safe_load(original.read_text())
    path = tmp_path / "testclient" / "testdb" / "tapdb-config.yaml"
    path.parent.mkdir(parents=True)
    cfg["target"].update(
        execution={"processes": 2, "workers": 5, "total_pool_size": 5},
        postgresql_tuning={"work_mem_kb": 2048},
        query_cache_size=0,
    )
    path.write_text(yaml.safe_dump(cfg))
    assert runtime_options(get_db_config(config_path=path)) == {
        "execution": ExecutionConfig(2, 5, 5),
        "tuning": PostgreSQLTuning(2048),
        "query_cache_size": 0,
    }
    for key, bad in (
        ("query_cache_size", None),
        ("execution", {"workers": -1}),
        ("postgresql_tuning", {"search_path": "public"}),
    ):
        broken = {**cfg, "target": {**cfg["target"], key: bad}}
        path.write_text(yaml.safe_dump(broken))
        with pytest.raises(RuntimeError, match="target"):
            get_db_config(config_path=path)


def test_statement_reuse_preserves_fresh_canonical_attribution():
    calls = []
    fake = SimpleNamespace(
        dialect=SimpleNamespace(name="postgresql"),
        execute=lambda stmt, params: calls.append((stmt, params)),
    )
    for actor in ("one", "two"):
        a = Attribution("service", "service", actor, "service", str(uuid4()), "read")
        ctx = TapdbTransactionContext(
            "/tmp/actor", "runtime", "Z", "service", None, actor, attribution=a
        )
        apply_transaction_context(fake, ctx, tuning=PostgreSQLTuning(8192, 1))
        settings = dict(json.loads(calls[-1][1]["settings"]))
        assert settings["session.current_username"] == actor
        assert settings["session.tapdb_attribution"] == json.dumps(
            asdict(a), sort_keys=True, separators=(",", ":")
        )
        assert settings["work_mem"] == "8192kB"
        assert settings["max_parallel_workers_per_gather"] == "1"
    assert calls[0][0] is calls[1][0]
    apply_transaction_context(fake, replace(ctx, schema_name="second"))
    assert calls[2][0] is not calls[0][0]


def test_pool_restores_session_defaults_and_replacement(bound_objects):
    params, selector, _ = bound_objects
    params.update(pool_size=1, tuning=PostgreSQLTuning(2048, 0), query_cache_size=0)
    probe = text(
        "SELECT pg_backend_pid(), current_setting('work_mem'), current_setting('max_parallel_workers_per_gather')"
    )
    with TAPDBConnection(**params) as conn:
        with conn.session_scope() as session:
            pid, mem, parallel = session.execute(probe).one()
            assert (mem, parallel) == ("2MB", "0")
        for commit in (True, False):
            with conn.session_scope(
                commit=commit, tuning=PostgreSQLTuning(8192, 2)
            ) as session:
                assert tuple(session.execute(probe).one()) == (pid, "8MB", "2")
            with conn.session_scope() as session:
                assert tuple(session.execute(probe).one()) == (pid, "2MB", "0")
        with pytest.raises(RuntimeError, match="abort"):
            with conn.session_scope(tuning=PostgreSQLTuning(1024)) as session:
                assert tuple(session.execute(probe).one()) == (pid, "1MB", "0")
                raise RuntimeError("abort")
        with conn.session_scope() as session:
            assert tuple(session.execute(probe).one()) == (pid, "2MB", "0")
        conn.engine.dispose()
        with conn.session_scope() as session:
            replacement, mem, parallel = session.execute(probe).one()
            assert replacement != pid and (mem, parallel) == ("2MB", "0")
        assert (
            conn.read_object(selector, tuning=PostgreSQLTuning(4096))["euid"]
            == selector.euid
        )
        conn.tenant_id = None
        with pytest.raises(ValueError, match="scope changed"):
            conn.read_object(selector)


def test_only_runtime_may_request_read_resources():
    options = dict(
        db_user="test",
        app_username="pytest",
        domain_code="Z",
        owner_repo_name="daylily-tapdb",
        config_identity="test:/tapdb.yaml",
        issuance_profile={"version": 1, "mode": "canonical"},
        engine_type="local",
        db_url="postgresql://offline.invalid/catalog",
    )
    with pytest.raises(ValueError, match="Execution"):
        TAPDBConnection(
            **options, connection_role="operator", tuning=PostgreSQLTuning(256)
        )
    with pytest.raises(ValueError, match="ExecutionConfig"):
        TAPDBConnection(**options, execution={"workers": 1})
    with TAPDBConnection(**options, connection_role="operator") as conn:
        with pytest.raises(ValueError, match="runtime"):
            conn.install_transaction_context(None, tuning=PostgreSQLTuning(512))
    with TAPDBConnection(**options) as conn:
        assert conn.execution_metadata["pool_sizes"] == (5,)
    with pytest.raises(RuntimeError, match="closed"):
        conn.read_object(None)
