"""Scope, privacy and outcome guarantees for TapDB diagnostics."""

import json
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from sqlalchemy import text

from daylily_tapdb import debug_timing, timing
from daylily_tapdb.performance import runtime_options
from daylily_tapdb.services.object_operations import ObjectSelector
from tests.test_integrity_v11 import connection, create
from tests.test_integrity_v11 import db as db


def test_timing_scopes(capsys):
    assert runtime_options({"debug_timing": True}) == {"debug_timing": True}
    with pytest.raises(ValueError):
        runtime_options({"debug_timing": "true"})
    with pytest.raises(ValueError), debug_timing(sample_rate=1.1):
        pass
    events = []
    with debug_timing(sink=events.append) as outer:
        with timing.phase("reader.group"):
            with debug_timing(sample_rate=0) as skipped, timing.phase("test.skip"):
                assert not timing.enabled()
            assert not skipped.events
            with timing.cli_timing(True) as streamed, timing.phase("search.objects"):
                pass
            assert not streamed.events
            with (
                pytest.raises(ValueError, match="private"),
                timing.phase("object.resolve"),
            ):
                raise ValueError("private")
        with ThreadPoolExecutor(1) as pool:
            assert not pool.submit(timing.enabled).result()
    assert not timing.enabled()
    assert events == outer.events
    assert events[0]["parent"] == "reader.group" and events[0]["outcome"] == "error"
    assert "private" not in str(events)
    assert events[-1]["duration_ms"] >= events[-1]["exclusive_ms"]
    assert outer.report()["reader.group"]["calls"] == 1
    assert json.loads(capsys.readouterr().err)["phase"] == "search.objects"
    with debug_timing(sink=lambda event: 1 / 0), timing.phase("graph.page"):
        pass


def test_timed_reads(db):
    with connection(db) as conn, conn.session_scope(commit=True) as session:
        uid = create(session, "sensitive customer name").uid
    selector = ObjectSelector(uid=uid, record_type="instance")
    with connection(db) as conn:
        assert conn.read_objects([]) == []
        with debug_timing() as trace:
            records = conn.read_objects([selector, selector])
        assert len(records) == 2 and records[0] == records[1]
        report = trace.report()
        assert (
            report["session.checkout"]["calls"]
            == report["session.rollback"]["calls"]
            == 1
        )
        # Both selectors now share one typed query, plus one context statement.
        assert report["object.resolve"]["calls"] == 1
        assert report["object.query"]["statements"] == 1
        assert report["object.materialize"]["calls"] == 1
        assert report["sql.execute"]["calls"] == 2
        assert records[0]["json_addl"] is not records[1]["json_addl"]
        assert "sensitive" not in str(trace.events) and "SELECT" not in str(
            trace.events
        )
        with (
            pytest.raises(RuntimeError),
            debug_timing() as failed,
            conn.session_scope(),
        ):
            raise RuntimeError("failure")
        assert "session.rollback" in failed.report()
        with debug_timing() as wrote, conn.session_scope(commit=True) as other:
            other.execute(text("SELECT 1"))
        assert "session.commit" in wrote.report()
        conn._debug_timing = True
        with conn.session_scope() as s:
            assert timing.enabled()
            timing.instrument(s.connection())
        assert not timing.enabled()


def test_stream_timing_preserves_order_and_reports_batches():
    import asyncio

    data = range(5)
    assert timing.inventory_records(data, 2, parallel=False) is data
    with debug_timing() as trace:
        assert list(timing.inventory_records(data, 2, parallel=False)) == list(data)
        assert list(timing.inventory_records(data, 2, parallel=True)) == list(data)
        with timing.phase("untrusted private string"):
            pass
        with pytest.raises(asyncio.CancelledError), timing.phase("reader.group"):
            raise asyncio.CancelledError
    assert trace.report()["migration.transfer"]["calls"] == 6
    assert trace.report()["migration.encode"]["calls"] == 3
    assert "private" not in str(trace.events)
    assert trace.events[-1]["outcome"] == "error"
    assert not timing.enabled()


def test_failing_sql_and_checkout(db):
    from sqlalchemy.exc import DBAPIError

    with connection(db) as conn:
        with conn.session_scope():
            pass
        with (
            debug_timing() as trace,
            pytest.raises(DBAPIError),
            conn.session_scope() as s,
        ):
            with timing.phase("reader.group"):
                s.execute(text("SELECT 1 / 0"))
    (event,) = [
        e
        for e in trace.events
        if e["phase"] == "sql.execute" and e["outcome"] == "error"
    ]
    (outer,) = [e for e in trace.events if e["phase"] == "reader.group"]
    assert event["parent_id"] == outer["span_id"]
    assert outer["statements"] == 1
    assert "session.pre_ping" in trace.report()
    assert "SELECT" not in str(trace.events)


def test_isolated_workers():
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor

    def collect(_):
        with debug_timing() as trace, timing.phase("reader.group"):
            pass
        return trace.events[0]["trace_id"]

    with debug_timing() as outer, ThreadPoolExecutor(2) as threads:
        assert len(set(threads.map(collect, range(4)))) == 4
        with ProcessPoolExecutor(
            1, mp_context=multiprocessing.get_context("spawn")
        ) as pool:
            assert not pool.submit(timing.enabled).result()
    assert not outer.events


def test_grouped_typed_selectors_scoped_order_and_errors(db):
    with connection(db) as conn:
        with conn.session_scope(commit=True) as session:
            left = create(session, "left")
            right = create(session, "right")
            identifier = uuid4()
            left.machine_uuid = identifier
            first = ObjectSelector(euid=left.euid, record_type="instance")
            second = ObjectSelector(euid=right.euid, record_type="instance")
            untyped = ObjectSelector(euid=right.euid)
            machine = ObjectSelector(machine_uuid=identifier)
            uid = ObjectSelector(uid=left.uid, record_type="instance")
        with debug_timing() as trace:
            items = conn.read_objects([second, first, second, machine, uid, untyped])
        assert [row["name"] for row in items] == [
            "right",
            "left",
            "right",
            "left",
            "left",
            "right",
        ]
        assert items[0] == items[2] == items[5]
        assert items[1] == items[3] == items[4]
        assert conn.read_objects([first]) == [items[1]]
        # Three typed groups. One independent ambiguity check across three tables.
        assert trace.report()["object.query"]["statements"] == 6
        with pytest.raises(LookupError, match="machine_uuid"):
            conn.read_objects([machine, ObjectSelector(machine_uuid=uuid4())])
        with conn.session_scope(commit=True) as session:
            from daylily_tapdb.services.object_operations import resolve_object

            row, _ = resolve_object(session, first)
            row.is_deleted = True
        with pytest.raises(LookupError, match="soft-deleted"):
            conn.read_objects([second, first])
        assert conn.read_objects([second, first], include_deleted=True)[1]["is_deleted"]


def test_pool_wait_is_distinct_from_ping_and_keeps_timeout():
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    class Resource:
        def rollback(self):
            pass

        def close(self):
            pass

    pool = timing.TracedQueuePool(Resource, pool_size=1, max_overflow=0, timeout=0)
    held = pool.connect()
    try:
        with debug_timing() as trace, pytest.raises(PoolTimeout):
            pool.connect()
        assert [(event["phase"], event["outcome"]) for event in trace.events] == [
            ("session.pool_wait", "error")
        ]
    finally:
        held.close()
    with debug_timing() as trace:
        pool.connect().close()
    assert trace.report()["session.pool_wait"]["calls"] == 1
    pool.dispose()
