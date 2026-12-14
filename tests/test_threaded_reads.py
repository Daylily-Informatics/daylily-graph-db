"""Independent reads use the same PostgreSQL runtime authority as a caller session."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session
from uuid6 import uuid7

from daylily_tapdb import runtime_principal
from daylily_tapdb.connection import TAPDBConnection
from daylily_tapdb.factory import InstanceFactory
from daylily_tapdb.models.template import generic_template
from daylily_tapdb.performance import PostgreSQLTuning, engine_options
from daylily_tapdb.security_context import (
    apply_transaction_context,
    reset_invocation_attribution,
    set_invocation_attribution,
)
from daylily_tapdb.services.object_operations import (
    ObjectSelector,
    get_object,
    read_objects,
    resolve_object,
)
from daylily_tapdb.templates import TemplateManager
from tests.test_runtime_principal_pg import TENANT_B, _context, _install_schema
from tests.test_runtime_principal_pg import principal_database as principal_database


@pytest.mark.parametrize("workers", [True, 0, -1, 1.5, 3])
def test_batch_requires_positive_workers_within_existing_pool(workers):
    runtime = SimpleNamespace(
        connection_role="runtime",
        engine=SimpleNamespace(pool=SimpleNamespace(size=lambda: 2)),
    )
    with pytest.raises(ValueError, match="max_workers"):
        read_objects(runtime, [], max_workers=workers)


def test_no_implicit_settings_or_worker_privileges():
    assert engine_options() == {}
    assert engine_options(PostgreSQLTuning()) == {}
    assert engine_options(query_cache_size=0) == {"query_cache_size": 0}
    with pytest.raises(ValueError, match="PostgreSQLTuning"):
        engine_options({"work_mem_kb": 1024})
    with pytest.raises(ValueError, match="work_mem_kb"):
        PostgreSQLTuning(work_mem_kb=63)
    with pytest.raises(ValueError, match="runtime"):
        read_objects(SimpleNamespace(connection_role="operator"), [])
    with pytest.raises(TypeError, match="include_deleted"):
        read_objects(SimpleNamespace(connection_role="runtime"), [], include_deleted=1)


@pytest.mark.parametrize("invalid", [False, -1, 1.5, "4096"])
def test_only_typed_resources_are_accepted(invalid):
    with pytest.raises(ValueError, match="work_mem_kb"):
        PostgreSQLTuning(work_mem_kb=invalid)
    with pytest.raises(ValueError, match="max_parallel_workers_per_gather"):
        PostgreSQLTuning(max_parallel_workers_per_gather=invalid)
    with pytest.raises(ValueError, match="query_cache_size"):
        engine_options(query_cache_size=invalid)


def test_runtime_settings_cannot_replace_existing_startup_options():
    args = dict(
        db_user="runtime",
        app_username="test:batch",
        engine_type="local",
        domain_code="Z",
        owner_repo_name="daylily-tapdb",
        schema_name="batch",
        config_identity="test:/explicit/batch.yaml",
        issuance_profile={"version": 1, "mode": "canonical"},
        db_url="postgresql://runtime@localhost/test?options=-cwork_mem%3D128kB",
        tuning=PostgreSQLTuning(work_mem_kb=256),
    )
    with pytest.raises(ValueError, match="runtime"):
        TAPDBConnection(**args, connection_role="operator")
    with pytest.raises(ValueError, match="conflicts"):
        TAPDBConnection(**args)


@pytest.fixture
def runtime(principal_database, tmp_path):
    cfg = principal_database
    runtime_principal.bootstrap_runtime_principal(cfg, apply=True)
    _install_schema(cfg)
    receipt = tmp_path / "binding.json"
    runtime_principal.bind_runtime_principal(cfg, receipt_path=receipt)
    runtime_principal.bind_runtime_principal(cfg, receipt_path=receipt, apply=True)
    with runtime_principal.operator_connection(cfg) as db, Session(db) as session:
        apply_transaction_context(session, _context(cfg), assert_runtime_role=False)
        other = session.scalar(
            select(generic_template.euid).where(
                generic_template.tenant_id == UUID(TENANT_B)
            )
        )
    assert other
    with TAPDBConnection(
        db_hostname=f"{cfg['host']}:{cfg['port']}",
        db_user=cfg["user"],
        db_pass=cfg["password"],
        db_name=cfg["database"],
        engine_type=cfg["engine_type"],
        app_username="test:batch",
        config_identity=cfg["config_path"],
        domain_code=cfg["domain_code"],
        owner_repo_name=cfg["owner_repo_name"],
        issuance_profile=cfg["issuance_profile"],
        schema_name=cfg["schema_name"],
        tenant_id=cfg["tenant_id"],
        pool_size=4,
        max_overflow=0,
        query_cache_size=64,
        tuning=PostgreSQLTuning(work_mem_kb=512, max_parallel_workers_per_gather=0),
    ) as conn:
        yield conn, ObjectSelector(record_type="template", euid=other)


def test_concurrent_batches_keep_fresh_binds_and_scopes(runtime, attributed_write):
    conn, hidden = runtime
    factory = InstanceFactory(TemplateManager(), domain_code=conn.domain_code)
    with conn.session_scope(commit=True) as session:
        first, second = [
            factory.create_instance(
                session,
                "set/scope-0/generic/1.0/",
                name,
                tenant_id=UUID(conn.tenant_id),
                create_children=False,
            )
            for name in ("First", "Second")
        ]
        first.machine_uuid = uuid7()
        by_uuid = ObjectSelector(machine_uuid=first.machine_uuid)
        assert first in session.dirty
        assert resolve_object(session, by_uuid)[0] is first
        assert first not in session.dirty
        assert (
            resolve_object(
                session, ObjectSelector(record_type="instance", uid=second.uid)
            )[0]
            is second
        )
        a, b = [
            ObjectSelector(record_type="instance", euid=r.euid) for r in (first, second)
        ]
        reference = [get_object(session, key) for key in (a, b)]
        assert session.execute(
            select(
                func.current_setting("work_mem"),
                func.current_setting("max_parallel_workers_per_gather"),
            )
        ).one() == ("512kB", "0")

    # Both callers must have two concurrent runtime transactions. Keep each
    # statement and its request-specific binds without recording SQL or credentials.
    rendezvous = Barrier(4)
    settings, lookups = {}, []

    def observe(db, statement, multiparams, params, options):
        if "settings" in params:
            bound = dict(json.loads(params["settings"]))
            actor = json.loads(bound["session.tapdb_attribution"])
            settings[db] = (
                statement,
                actor["request_id"],
                bound["session.current_tenant_id"],
            )
            rendezvous.wait(timeout=10)
        if "lookup_value" in params:
            lookups.append((statement, settings[db][1], params["lookup_value"]))

    def batch(request, keys):
        token = set_invocation_attribution(
            replace(attributed_write, request_id=request)
        )
        try:
            return read_objects(conn, keys, max_workers=2)
        finally:
            reset_invocation_attribution(token)

    event.listen(conn.engine, "before_execute", observe)
    try:
        with ThreadPoolExecutor(max_workers=2) as callers:
            left = callers.submit(batch, "left", [a, a])
            right = callers.submit(batch, "right", [b, a])
            assert left.result() == [reference[0], reference[0]]
            assert right.result() == reference[::-1]
    finally:
        event.remove(conn.engine, "before_execute", observe)
    assert len(settings) == 4
    assert all(tenant == conn.tenant_id for _, _, tenant in settings.values())
    assert len({id(stmt) for stmt, *_ in settings.values()}) == 1
    assert len({id(stmt) for stmt, *_ in lookups}) == 1
    assert sorted((actor, key) for _, actor, key in lookups) == sorted(
        [("left", a.euid), ("left", a.euid), ("right", b.euid), ("right", a.euid)]
    )

    def failing_batch():
        yield hidden
        yield a
        pytest.fail("Selectors beyond the failed batch were consumed")

    with pytest.raises(LookupError, match="not found"):
        read_objects(conn, failing_batch(), max_workers=2)
    assert conn.engine.pool.checkedout() == 0
    assert read_objects(conn, iter([a, b])) == reference
