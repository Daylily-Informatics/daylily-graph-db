"""Offline execution tests use real spawn and replace only the database boundary."""

from __future__ import annotations

import multiprocessing as mp
import os
from concurrent.futures import CancelledError, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from threading import Barrier, Event
from types import SimpleNamespace

import pytest
from meridian_euid.base23 import CodecError

from daylily_tapdb import connection, execution
from daylily_tapdb.execution import ExecutionConfig, IndependentReader, _child_main
from daylily_tapdb.performance import PostgreSQLTuning
from daylily_tapdb.security_context import (
    Attribution,
    invocation_attribution,
    reset_invocation_attribution,
    set_invocation_attribution,
)
from daylily_tapdb.services import object_operations
from daylily_tapdb.services.object_operations import ObjectSelector


def _selector(uid=1):
    return ObjectSelector(uid=uid, record_type="instance")


def _actor(name):
    return Attribution("service", "issuer", name, "service", name, "read")


class _OfflineConnection:
    connection_role = "runtime"

    def __init__(self, **kwargs):
        self.options = kwargs
        self.engine = SimpleNamespace(pool=SimpleNamespace(checkedout=lambda: 0))
        self.attribution = kwargs.get("attribution")
        self.entered = Event()
        self.release = Event()
        self.worker_pair = Barrier(2)
        self.closed = False

    @contextmanager
    def session_scope(self, *, commit, **options):
        assert commit is False
        assert not self.closed
        yield self, options

    def close(self):
        self.closed = True


def _get_object(session, selector, *, include_deleted):
    conn, options = session
    if selector.uid == 2:
        conn.entered.set()
        assert conn.release.wait(20), "test did not release the parent reader"
    if selector.uid == 3:
        raise LookupError("object is soft-deleted")
    if selector.uid == 4:
        raise CodecError("CHECK", "historical checksum mismatch")
    if selector.uid == 5:
        raise OSError("private driver parameters")
    if selector.uid == 6:
        raise RuntimeError("ambiguous")
    if selector.uid in (7, 8):
        conn.worker_pair.wait(15)
    actor = invocation_attribution()
    return {
        "uid": selector.uid,
        "pid": os.getpid(),
        "actor": actor.request_id if actor else None,
        "include_deleted": include_deleted,
        "tuning": dict(options["tuning"].settings()) if "tuning" in options else {},
        "pool": conn.options.get("pool_size"),
        "overflow": conn.options.get("max_overflow"),
    }


def _spawn_offline(channels, kwargs):
    connection.TAPDBConnection = _OfflineConnection
    object_operations.get_object = _get_object
    assert "attribution" not in kwargs
    assert kwargs["execution"].processes == 1
    _child_main(channels, kwargs)


def _exit_worker(channels, kwargs):
    # Close the worker side without returning a response.
    for channel in channels:
        channel.close()


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setattr(object_operations, "get_object", _get_object)
    monkeypatch.setattr(execution, "_child_main", _spawn_offline)
    return _OfflineConnection()


def _reader(conn, processes=2, **kwargs):
    return IndependentReader(
        conn,
        plan=ExecutionConfig(processes=processes, workers=3).resolve(
            pool_size=5, max_overflow=3
        ),
        connection_kwargs=conn.options,
        **kwargs,
    )


@contextmanager
def _occupied_parent(reader, conn):
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(reader.read_object, _selector(2))
        try:
            assert conn.entered.wait(10)
            yield
        finally:
            conn.release.set()
            assert first.result()["pid"] == os.getpid()


def test_automatic_limits_preserve_one_aggregate_budget(monkeypatch):
    monkeypatch.setattr(execution, "_cpu_count", lambda: 2)
    cfg = ExecutionConfig.from_mapping({"workers": 17, "total_pool_size": 13})
    plan = cfg.resolve(pool_size=5, max_overflow=3)
    assert (plan.processes, plan.workers) == (2, 17)
    assert plan.pool_sizes == (7, 6)
    assert plan.worker_counts == (9, 8)
    assert plan.overflows == (2, 1)
    assert ExecutionConfig().resolve(pool_size=1, max_overflow=0).workers == 1
    with pytest.raises(FrozenInstanceError):
        setattr(cfg, "workers", 1)


@pytest.mark.parametrize(
    "values",
    [
        {"processes": "AUTO"},
        {"processes": 0},
        {"processes": True},
        {"processes": 1.5},
        {"workers": False},
        {"workers": -1},
        {"total_pool_size": "5"},
        {"workers": None},
        {"max_overflow": 1},
        [],
    ],
)
def test_invalid_config_does_not_select_implicit_resources(values):
    with pytest.raises(ValueError):
        ExecutionConfig.from_mapping(values)


@pytest.mark.parametrize(
    "processes, workers, pool, overflow",
    [(3, 2, 5, 0), (2, 2, 1, 0), (1, 1, 0, 2), (1, 1, 1, -1), (1, 1, 1, True)],
)
def test_invalid_aggregate_resources_rejected(processes, workers, pool, overflow):
    with pytest.raises(ValueError):
        ExecutionConfig(processes, workers).resolve(
            pool_size=pool, max_overflow=overflow
        )


def test_cpu_source_respects_affinity_and_unknown_count(monkeypatch):
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {1, 2}, raising=False)
    assert execution._cpu_count() == 2
    monkeypatch.delattr(os, "sched_getaffinity")
    monkeypatch.setattr(os, "cpu_count", lambda: None)
    with pytest.raises(ValueError, match="CPU"):
        execution._cpu_count()
    assert ExecutionConfig(1).resolve(pool_size=2, max_overflow=1).processes == 1


def test_single_read_is_inline_and_resets_callers_context(offline):
    reader = _reader(offline)
    token = set_invocation_attribution(_actor("ambient"))
    try:
        offline.attribution = _actor("connection")
        response = reader.read_object(_selector())
        assert response["actor"] == "connection"
        assert response["pid"] == os.getpid()
        assert reader.metadata["active_processes"] == 1
        with pytest.raises(LookupError, match="soft-deleted"):
            reader.read_object(_selector(3))
        assert invocation_attribution().request_id == "ambient"
    finally:
        reset_invocation_attribution(token)
        reader.close()
    reader.close()
    assert not offline.closed
    assert reader.metadata["active_processes"] == 0
    with pytest.raises(RuntimeError, match="closed"):
        reader.read_object(_selector())


def test_one_process_keeps_concurrent_reads_inline(offline):
    reader = _reader(offline, processes=1)
    with _occupied_parent(reader, offline):
        assert reader.read_object(_selector())["pid"] == os.getpid()
    reader.close()


def test_two_child_threads_keep_overlapping_attributions_separate(offline):
    # A caller owns the only parent checkout. Two simulated child reads must
    # rendezvous in that same worker process before either can return.
    offline.engine.pool.checkedout = lambda: 1
    reader = IndependentReader(
        offline,
        plan=ExecutionConfig(processes=2, workers=4).resolve(
            pool_size=2, max_overflow=0
        ),
        connection_kwargs=offline.options,
    )

    def read(uid):
        token = set_invocation_attribution(_actor(str(uid)))
        try:
            return reader.read_object(_selector(uid))
        finally:
            reset_invocation_attribution(token)

    try:
        with ThreadPoolExecutor(max_workers=2) as callers:
            first, second = callers.map(read, [7, 8])
        assert first["pid"] == second["pid"] != os.getpid()
        assert (first["actor"], second["actor"]) == ("7", "8")
        assert reader.read_object(_selector())["actor"] is None
    finally:
        reader.close()


def test_close_drains_one_running_read_and_rejects_new_work(offline):
    reader = _reader(offline, processes=1)
    with ThreadPoolExecutor(max_workers=2) as callers:
        pending = callers.submit(reader.read_object, _selector(2))
        try:
            assert offline.entered.wait(10)
            closing = callers.submit(reader.close)
            with reader._condition:
                assert reader._condition.wait_for(lambda: reader._closing, timeout=10)
            with pytest.raises(RuntimeError, match="closed"):
                reader.read_object(_selector())
            assert not closing.done()
        finally:
            offline.release.set()
        assert pending.result()["uid"] == 2
        closing.result()


def test_daemon_host_cannot_silently_change_execution(monkeypatch, offline):
    reader = _reader(offline)
    monkeypatch.setattr(mp, "current_process", lambda: SimpleNamespace(daemon=True))
    try:
        with _occupied_parent(reader, offline):
            with pytest.raises(RuntimeError, match="daemon"):
                reader.read_object(_selector())
    finally:
        reader.close()


def test_spawn_reuses_transport_with_fresh_actor_and_tuning(offline):
    reader = _reader(offline, mp_context=mp.get_context("spawn"))
    try:
        with _occupied_parent(reader, offline):
            token = set_invocation_attribution(_actor("request"))
            try:
                result = reader.read_object(
                    _selector(),
                    include_deleted=True,
                    tuning=PostgreSQLTuning(work_mem_kb=1024),
                )
                assert result["pid"] != os.getpid()
                assert result["actor"] == "request"
                assert result["include_deleted"] is True
                assert result["tuning"] == {"work_mem": "1024kB"}
                assert (result["pool"], result["overflow"]) == (2, 1)
                with pytest.raises(LookupError, match="soft-deleted"):
                    reader.read_object(_selector(3))
            finally:
                reset_invocation_attribution(token)
            clean = reader.read_object(_selector())
            assert clean["actor"] is None
            assert clean["pid"] == result["pid"]
            assert clean["tuning"] == {}
            assert not clean["include_deleted"]
            with pytest.raises(CodecError, match="CHECK") as err:
                reader.read_object(_selector(4))
            assert err.value.code == "CHECK"
            with pytest.raises(RuntimeError, match="ambiguous"):
                reader.read_object(_selector(6))
            with pytest.raises(RuntimeError, match="OSError") as caught:
                reader.read_object(_selector(5))
            assert "private" not in str(caught.value)
            assert reader.metadata["active_processes"] == 2
            assert reader.metadata["child_cpu_seconds"] > 0
    finally:
        reader.close()


def test_failed_child_never_retries_as_a_parent_read(monkeypatch, offline):
    monkeypatch.setattr(execution, "_child_main", _exit_worker)
    reader = _reader(offline)
    try:
        with _occupied_parent(reader, offline):
            with pytest.raises(BrokenProcessPool):
                reader.read_object(_selector())
        with pytest.raises(BrokenProcessPool):
            reader.read_object(_selector())
    finally:
        reader.close()


def test_cancelled_read_never_delivers_late_reply_to_another_caller(
    monkeypatch, offline
):
    reader = _reader(offline)
    try:
        with _occupied_parent(reader, offline):
            assert reader.read_object(_selector())["pid"] != os.getpid()
            pipe = reader._children[1].available[0]

            def cancel_before_receive():
                raise CancelledError

            with monkeypatch.context() as patch:
                patch.setattr(pipe, "recv", cancel_before_receive)
                with pytest.raises(CancelledError):
                    reader.read_object(_selector(9))
            assert pipe.poll(10), "the interrupted request should leave an unread reply"
            with pytest.raises(BrokenProcessPool):
                reader.read_object(_selector(10))
        with pytest.raises(BrokenProcessPool):
            reader.read_object(_selector(11))
    finally:
        reader.close()


def test_worker_init_failure_does_not_disclose_connection_parameters(monkeypatch):
    def fail(**kwargs):
        raise ValueError("sensitive driver details")

    monkeypatch.setattr(connection, "TAPDBConnection", fail)
    with pytest.raises(RuntimeError, match="initialization failed") as error:
        _child_main([], {})
    assert "sensitive" not in str(error.value)
    assert error.value.__suppress_context__


def test_refuse_unsupported_boundaries(monkeypatch, offline):
    offline.connection_role = "operator"
    with pytest.raises(ValueError, match="runtime"):
        _reader(offline)
    offline.connection_role = "runtime"
    if "fork" in mp.get_all_start_methods():
        with pytest.raises(ValueError, match="spawn"):
            _reader(offline, mp_context=mp.get_context("fork"))
    reader = _reader(offline)
    with pytest.raises(TypeError, match="ObjectSelector"):
        reader.read_object(offline)
    with pytest.raises(TypeError, match="include_deleted"):
        reader.read_object(_selector(), include_deleted=1)
    with pytest.raises(TypeError, match="tuning"):
        reader.read_object(_selector(), tuning={"work_mem_kb": 1024})
    with monkeypatch.context() as patch:
        patch.setattr(reader, "_owner_pid", -1)
        with pytest.raises(RuntimeError, match="inherited"):
            reader.read_object(_selector())
    reader.close()
