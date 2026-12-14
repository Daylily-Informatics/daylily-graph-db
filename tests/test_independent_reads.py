"""Native independent reads on isolated PostgreSQL with a bound runtime principal."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from threading import Event
from uuid import UUID

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from daylily_tapdb import execution, runtime_principal
from daylily_tapdb.connection import TAPDBConnection
from daylily_tapdb.execution import ExecutionConfig
from daylily_tapdb.factory import InstanceFactory
from daylily_tapdb.models.template import generic_template
from daylily_tapdb.security_context import apply_transaction_context
from daylily_tapdb.services.object_operations import (
    ObjectSelector,
    get_object,
    resolve_object,
    soft_delete_object,
    update_object,
)
from daylily_tapdb.templates import TemplateManager
from tests.test_runtime_principal_pg import TENANT_B, _context, _install_schema
from tests.test_runtime_principal_pg import governed_tenant as governed_tenant
from tests.test_runtime_principal_pg import principal_database as principal_database


def _runtime_options(cfg):
    return dict(
        db_hostname=f"{cfg['host']}:{cfg['port']}",
        db_user=cfg["user"],
        db_pass=cfg["password"],
        db_name=cfg["database"],
        engine_type=cfg["engine_type"],
        app_username="test:independent-read",
        config_identity=cfg["config_path"],
        domain_code=cfg["domain_code"],
        owner_repo_name=cfg["owner_repo_name"],
        issuance_profile=cfg["issuance_profile"],
        schema_name=cfg["schema_name"],
        tenant_id=cfg["tenant_id"],
        pool_size=2,
        max_overflow=0,
    )


@pytest.fixture
def bound_objects(principal_database, tmp_path):
    """Use owner-minted identities from the real role and tenant isolation fixture."""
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
    params = _runtime_options(cfg)
    with TAPDBConnection(**params) as conn, conn.session_scope(commit=True) as writer:
        row = InstanceFactory(
            TemplateManager(), domain_code=cfg["domain_code"]
        ).create_instance(
            writer,
            "set/scope-0/generic/1.0/",
            "Original",
            properties={"kind": "document"},
            create_children=False,
            tenant_id=UUID(cfg["tenant_id"]),
        )
        selector = ObjectSelector(record_type="instance", euid=row.euid)
    return params, selector, ObjectSelector(record_type="template", euid=other)


def test_automatic_partition_first_overlap_and_shutdown(bound_objects, monkeypatch):
    params, visible, hidden = bound_objects
    monkeypatch.setattr(execution, "_cpu_count", lambda: 2)
    with TAPDBConnection(**params) as conn:
        assert conn.engine.pool.size() == 2
        with conn.session_scope() as session:
            attached, kind = resolve_object(session, visible)
            assert kind == "instance"
            assert resolve_object(session, visible)[0] is attached
            reference = get_object(session, visible)
            with pytest.raises(RuntimeError, match="active pool"):
                conn.read_object(visible)
        assert conn.read_object(visible) == reference
        assert conn.engine.pool.size() == 1
        assert conn.execution_metadata["active_processes"] == 1
        assert conn.execution_metadata["pool_sizes"] == (1, 1)
        assert conn.execution_metadata["overflows"] == (0, 0)
        with pytest.raises(LookupError, match="not found"):
            conn.read_object(hidden)

        entered, release = Event(), Event()

        def hold_parent(*args):
            entered.set()
            assert release.wait(20), "test did not release the parent request"

        event.listen(conn.engine, "before_cursor_execute", hold_parent, once=True)
        with ThreadPoolExecutor(max_workers=1) as callers:
            pending = callers.submit(copy_context().run, conn.read_object, visible)
            try:
                assert entered.wait(10)
                with pytest.raises(LookupError, match="not found"):
                    conn.read_object(hidden)
                child = conn.read_object(visible)
                assert child == reference
                assert child["tenant_id"] == params["tenant_id"]
                assert conn.execution_metadata["active_processes"] == 2
                assert conn.execution_metadata["child_cpu_seconds"] > 0
            finally:
                release.set()
            assert pending.result() == reference
        conn.tenant_id = TENANT_B
        with pytest.raises(ValueError, match="scope changed"):
            conn.read_object(visible)
    assert conn.execution_metadata["active_processes"] == 0
    with pytest.raises(RuntimeError, match="closed"):
        conn.read_object(visible)


def test_declared_shares_isolate_writes_and_refresh_payloads(bound_objects):
    params, visible, hidden = bound_objects
    allocation = ExecutionConfig(processes=2, workers=2)
    with TAPDBConnection(**params, execution=allocation) as conn:
        assert conn.engine.pool.size() == 1
        before = conn.read_object(visible)
        # The writer occupies the parent's entire share. Independent reads use
        # the child, never this session or its uncommitted changes.
        with conn.session_scope(commit=True) as writer:
            update_object(
                writer,
                visible,
                {"name": "Committed"},
                actor=params["app_username"],
                dry_run=False,
                expected_revision=before["record_revision"],
            )
            assert get_object(writer, visible)["name"] == "Committed"
            assert conn.read_object(visible) == before
            with pytest.raises(LookupError, match="not found"):
                conn.read_object(hidden)
            assert conn.execution_metadata["active_processes"] == 2
        committed = conn.read_object(visible)
        assert committed["name"] == "Committed"
        assert committed["record_revision"] > before["record_revision"]
        with conn.session_scope(commit=True) as writer:
            # This second read uses the same child and a new transaction.
            assert conn.read_object(visible) == committed
            soft_delete_object(
                writer,
                visible,
                actor=params["app_username"],
                dry_run=False,
                expected_revision=committed["record_revision"],
            )
        with conn.session_scope():
            with pytest.raises(LookupError, match="soft-deleted"):
                conn.read_object(visible)
            assert conn.read_object(visible, include_deleted=True)["is_deleted"] is True
        with pytest.raises(LookupError, match="soft-deleted"):
            conn.read_object(visible)


def test_unbound_tenant_cannot_use_new_api(bound_objects):
    params, visible, _ = bound_objects
    with TAPDBConnection(
        **{**params, "tenant_id": TENANT_B}, execution=ExecutionConfig(processes=1)
    ) as conn:
        with pytest.raises(DBAPIError, match="does not match immutable"):
            conn.read_object(visible)


def test_worker_rebuilds_versioned_issuance_policy_without_other_owner_access(
    governed_tenant,
):
    cfg, actor, references = governed_tenant
    template = ObjectSelector(record_type="template", euid=references["3.0"].euid)
    hidden = ObjectSelector(record_type="instance", euid=actor.euid)
    with TAPDBConnection(
        **_runtime_options(cfg), execution=ExecutionConfig(processes=2)
    ) as conn:
        with conn.session_scope() as caller:
            reference = get_object(caller, template)
            assert reference["euid_spec_version"] == "2.0.0"
            assert conn.read_object(template) == reference
            assert conn.execution_metadata["active_processes"] == 2
            with pytest.raises(LookupError, match="not found"):
                conn.read_object(hidden)
