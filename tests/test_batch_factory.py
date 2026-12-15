"""Batch factory contract on disposable PostgreSQL with native identity and audit."""

from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError

from daylily_tapdb.audit import query_audit_trail
from daylily_tapdb.external_references import TAPDB_OBJECT_TEMPLATE_CODE
from daylily_tapdb.factory import BatchInstance, BatchLink, InstanceFactory
from daylily_tapdb.factory.instance import IdentityClaimOutcome, IdentityScope
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage
from daylily_tapdb.templates.manager import TemplateManager
from daylily_tapdb.timing import debug_timing
from tests.test_integrity_v11 import connection, create
from tests.test_integrity_v11 import db as db

TEMPLATE = "message/webhook/event/1.0/"


def factory():
    return InstanceFactory(TemplateManager(), domain_code="Z")


def test_batch_orders_dependencies_and_uses_native_evidence(db):
    writer = factory()
    shared = {"nested": ["original"]}
    payloads = [BatchInstance(TEMPLATE, name, shared) for name in ("C", "A", "B")]
    edges = [BatchLink(2, 0), BatchLink(0, 1, "derived_from")]
    with connection(db) as conn, conn.session_scope(commit=True) as session:
        manager = writer.template_manager
        flushes = []
        event.listen(session, "before_flush", lambda s, *_: flushes.append(len(s.new)))
        with (
            patch.object(manager, "get_template", wraps=manager.get_template) as lookup,
            debug_timing() as trace,
        ):
            objects, links = writer.create_batch(session, payloads, edges)
            assert lookup.call_count == 1
            assert flushes == [3, 2]
            assert [
                x["batch_size"]
                for x in trace.events
                if x["phase"].startswith("factory.flush")
            ] == [3, 2]
            for phase in ("factory.flush_instances", "factory.flush_links"):
                statements = trace.report()[phase]["statements"]
                assert statements > 0
                assert statements == sum(
                    event["phase"] == "sql.execute" and event["parent"] == phase
                    for event in trace.events
                )
            assert [item.name for item in objects] == ["C", "A", "B"]
            assert [
                (
                    link.parent_instance_uid,
                    link.child_instance_uid,
                    link.relationship_type,
                )
                for link in links
            ] == [
                (objects[2].uid, objects[0].uid, "contains"),
                (objects[0].uid, objects[1].uid, "derived_from"),
            ]
            ids = [row.euid for row in objects + links]
            assert all(ids) and len(set(ids)) == 5
            assert (
                objects[0].json_addl["properties"]["nested"]
                is not objects[1].json_addl["properties"]["nested"]
            )
            shared["nested"].append("changed")
            assert objects[0].json_addl["properties"]["nested"] == ["original"]
            more, empty = writer.create_batch(session, payloads[:1])
            assert len(more) == 1 and empty == [] and lookup.call_count == 2
    with connection(db) as conn, conn.session_scope() as session:
        for identity in ids:
            (entry,) = query_audit_trail(session, euid=identity)
            assert entry.operation_type == "INSERT"
            assert entry.revision == 1
            assert entry.attribution["actor_subject"] == "person-not-a-uuid"


def test_batch_error_rolls_back_even_when_caller_handles_it(db):
    writer = factory()
    with connection(db) as conn, conn.session_scope(commit=True) as session:
        before = create(session, "prior work")
        specs = [
            BatchInstance(TEMPLATE, "batch first"),
            BatchInstance(TEMPLATE, "batch second"),
        ]
        rolled_back = []

        def fail_after_lineage_insert(active, context):
            rolled_back.extend(row.euid for row in active.new)
            if any(isinstance(row, generic_instance_lineage) for row in active.new):
                raise ValueError("link failed")

        event.listen(session, "after_flush", fail_after_lineage_insert)
        with pytest.raises(ValueError, match="link failed"):
            writer.create_batch(session, specs, [BatchLink(0, 1)])
        event.remove(session, "after_flush", fail_after_lineage_insert)
        assert len(rolled_back) == 3
        for identity in rolled_back:
            assert query_audit_trail(session, euid=identity) == []
        assert (
            session.query(generic_instance).filter_by(name="batch first").first()
            is None
        )
        with pytest.raises(ValueError, match="Template not found"):
            writer.create_batch(
                session,
                [*specs, BatchInstance("message/webhook/unknown/1.0/", "missing")],
            )
        with pytest.raises(PermissionError, match="ExternalReferenceService"):
            writer.create_batch(
                session, [BatchInstance(TAPDB_OBJECT_TEMPLATE_CODE, "blocked")]
            )
        with pytest.raises(DBAPIError):
            writer.create_batch(
                session,
                [*specs, BatchInstance(TEMPLATE, "ungranted", tenant_id=uuid4())],
            )
        assert (
            session.query(generic_instance).filter_by(name="batch second").first()
            is None
        )
        assert session.get(generic_instance, before.uid) is before


def test_batch_requires_explicit_valid_object_and_link_positions(db):
    writer = factory()
    specs = [BatchInstance(TEMPLATE, "unwritten")]
    with connection(db) as conn, conn.session_scope() as session:
        for inputs, edges in [
            ([], []),
            ([None], []),
            (specs, [None]),
            (specs, [BatchLink(0, 1)]),
            (specs, [BatchLink(-1, 0)]),
            (specs, [BatchLink(True, 0)]),
        ]:
            with pytest.raises(ValueError):
                writer.create_batch(session, inputs, edges)
        assert not session.new
    with pytest.raises(RuntimeError, match="active transaction"):
        writer.create_batch(session, specs)


def test_batch_commit_belongs_to_the_caller(db):
    with connection(db) as conn:
        with conn.session_scope(commit=False) as session:
            rows, _ = factory().create_batch(
                session, [BatchInstance(TEMPLATE, "rollback")]
            )
            identity = rows[0].euid
        with conn.session_scope() as session:
            assert query_audit_trail(session, euid=identity) == []


def test_identity_claim_hydrates_the_inserted_instance_without_a_lookup(db):
    writer = factory()
    key = f"batch:{uuid4()}"
    with connection(db) as conn, conn.session_scope() as session:
        statements = []

        def capture(_conn, _cursor, stmt, *_args):
            statements.append(stmt.strip().upper())

        event.listen(session.connection(), "before_cursor_execute", capture)
        result = writer.claim_instance_by_identity(
            session,
            template_code=TEMPLATE,
            identity_key=key,
            name="claim",
            scope=IdentityScope.GLOBAL,
        )
        assert result.outcome is IdentityClaimOutcome.CREATED
        assert result.instance.euid and result.instance.uid
        assert result.instance.record_revision == 1
        assert result.instance.identity_key == key
        assert result.instance in session
        insert = next(i for i, sql in enumerate(statements) if sql.startswith("INSERT"))
        assert "RETURNING" in statements[insert]
        assert not any(sql.startswith("SELECT") for sql in statements[insert + 1 :])
