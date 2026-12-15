"""Scoped, value-free timing. Spans are private to an operation, never persisted in TapDB."""

from __future__ import annotations

import json
import logging
import os
import sys
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from math import ceil
from secrets import randbelow
from time import perf_counter_ns
from typing import Any, ParamSpec, TypeVar
from uuid import uuid4

from sqlalchemy import event
from sqlalchemy.pool import QueuePool
from sqlalchemy.util.queue import Queue

_log = logging.getLogger("daylily_tapdb.timing")


# Internal call sites only. Never treat an input string as an operation label.
_PHASES = frozenset(
    {
        "audit.query",
        "factory.create_batch",
        "factory.flush_instances",
        "factory.flush_links",
        "factory.resolve_template",
        "graph.build",
        "graph.edges",
        "graph.hydrate",
        "graph.materialize",
        "graph.nodes",
        "graph.page",
        "graph.prefetch",
        "graph.references",
        "graph.revision",
        "graph.encode",
        "graph.hash",
        "migration.acquire_fence",
        "migration.adapt",
        "migration.apply",
        "migration.compare",
        "migration.encode",
        "migration.inventory",
        "migration.preflight",
        "migration.reconcile",
        "migration.release_fence",
        "migration.transfer",
        "migration.typed_apply",
        "migration.typed_plan",
        "migration.wait_for_encoding",
        "migration.write_receipt",
        "object.query",
        "object.materialize",
        "object.resolve",
        "object.serialize",
        "reader.dispatch",
        "reader.group",
        "search.candidate",
        "search.combined",
        "search.external",
        "search.format",
        "search.load",
        "search.objects",
        "session.begin",
        "session.checkout",
        "session.close",
        "session.commit",
        "session.construct",
        "session.context",
        "session.pool_wait",
        "session.pre_ping",
        "session.reserve",
        "session.rollback",
        "sql.execute",
    }
)


@dataclass
class TimingTrace:
    pid: int = field(default_factory=os.getpid)
    trace_id: str = field(default_factory=lambda: uuid4().hex)
    events: list[dict[str, Any]] = field(default_factory=list)
    sink: Callable | None = None
    retain_events: bool = True

    def report(self):
        groups = defaultdict(list)
        statements: dict[str, int] = defaultdict(int)
        for item in self.events:
            statements[item["phase"]] += item["statements"]
            groups[item["phase"]].append(item["duration_ms"])
        summary = {}
        for name, values in groups.items():
            values.sort()
            summary[name] = {
                "calls": len(values),
                "statements": statements[name],
                "total_ms": sum(values),
                **{
                    f"p{p}_ms": values[ceil(p * len(values) / 100) - 1]
                    for p in (50, 95, 99)
                },
            }
        return summary

    def emit(self, record):
        record["trace_id"] = self.trace_id
        if self.retain_events:
            self.events.append(record)
        try:
            if self.sink is not None:
                self.sink(dict(record))
            else:
                _log.info("%s", json.dumps(record))
        except Exception:
            # An unavailable diagnostics destination cannot change a transaction.
            return


@dataclass
class _Span:
    name: str
    parent: _Span | None
    start: int = field(default_factory=perf_counter_ns)
    children: int = 0
    span_id: str = field(default_factory=lambda: uuid4().hex)
    statements: int = 0

    def finish(self, trace, failed=False, rows=None, batch_size=None, elapsed_ns=None):
        duration = perf_counter_ns() - self.start if elapsed_ns is None else elapsed_ns
        if self.parent is not None:
            self.parent.children += duration
            self.parent.statements += self.statements
        trace.emit(
            dict(
                phase=self.name,
                span_id=self.span_id,
                parent_id=self.parent.span_id if self.parent else None,
                statements=self.statements,
                started_ns=self.start,
                parent=self.parent.name if self.parent else None,
                duration_ms=duration / 1e6,
                exclusive_ms=max(0, duration - self.children) / 1e6,
                outcome="error" if failed else "ok",
                rows=rows,
                batch_size=batch_size,
            )
        )


_trace: ContextVar[TimingTrace | None] = ContextVar("tapdb_trace", default=None)
_parent: ContextVar[_Span | None] = ContextVar("tapdb_span", default=None)


@contextmanager
def debug_timing(
    *,
    sink: Callable | None = None,
    sample_rate: float = 1.0,
    retain_events: bool = True,
) -> Iterator[TimingTrace]:
    """Enable tracing in the current execution context. Only use trusted local sinks."""
    if not 0 <= sample_rate <= 1:
        raise ValueError("sample_rate must be between zero and one")
    trace = TimingTrace(sink=sink, retain_events=retain_events)
    selected = sample_rate == 1 or randbelow(1000000) < sample_rate * 1000000
    token = _trace.set(trace if selected else None)
    parent = _parent.set(None)
    pending = _pending.set(None)
    try:
        yield trace
    finally:
        _finish_failed()
        _pending.reset(pending)
        _parent.reset(parent)
        _trace.reset(token)


def _active():
    trace = _trace.get()
    return trace if trace is not None and trace.pid == os.getpid() else None


def enabled():
    return _active() is not None


def cli_timing(active):
    if not active:
        return _OFF
    return debug_timing(
        sink=lambda record: print(json.dumps(record), file=sys.stderr),
        retain_events=False,
    )


@contextmanager
def _record(trace, name, batch_size):
    span = _Span(name, _parent.get())
    token = _parent.set(span)
    failed = True
    try:
        yield
        failed = False
    finally:
        _finish_failed()
        _parent.reset(token)
        span.finish(trace, failed, batch_size=batch_size)


_OFF = nullcontext()


def phase(name, *, batch_size=None):
    trace = _active()
    if trace is None or name not in _PHASES:
        return _OFF
    return _record(trace, name, batch_size if type(batch_size) is int else None)


_P = ParamSpec("_P")
_R = TypeVar("_R")


def timed(name: str) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    def decorate(fn: Callable[_P, _R]) -> Callable[_P, _R]:
        @wraps(fn)
        def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            if not enabled():
                return fn(*args, **kwargs)
            with phase(name):
                return fn(*args, **kwargs)

        return wrapped

    return decorate


class _CheckoutQueue(Queue):
    """Time the blocking pool acquisition only, excluding connects and pings."""

    def get(self, block=True, timeout=None):
        if not block or not enabled():
            return super().get(block, timeout)
        with phase("session.pool_wait"):
            return super().get(block, timeout)


class TracedQueuePool(QueuePool):
    # SQLAlchemy 2.0 selects its sync/async queue via this extension point.
    # Leave overflow, recycling, disconnect handling and timeouts to QueuePool.
    _queue_class = _CheckoutQueue


def instrument(connection):
    """Attach only to a checked-out SQLAlchemy Connection, never to a pooled engine."""
    if not enabled() or event.contains(connection, "before_cursor_execute", _before):
        return
    event.listen(connection, "before_cursor_execute", _before)
    event.listen(connection, "after_cursor_execute", _after)


def _before(conn, cursor, statement, parameters, context, many):
    if enabled():
        _finish_failed()
        context._tapdb_span = _Span("sql.execute", _parent.get(), statements=1)
        _pending.set(context._tapdb_span)


def _after(conn, cursor, statement, parameters, context, many):
    span = getattr(context, "_tapdb_span", None)
    trace = _active()
    if span is not None and trace is not None:
        _pending.set(None)
        n = cursor.rowcount
        span.finish(trace, rows=n if n >= 0 else None)


# SQLAlchemy does not dispatch after_cursor_execute on error. Close the pending
# statement on unwind, or before the next statement if the caller caught it.
_pending: ContextVar[_Span | None] = ContextVar("tapdb_statement", default=None)


def _finish_failed():
    span = _pending.get()
    trace = _active()
    if span is not None and trace is not None:
        _pending.set(None)
        span.finish(trace, failed=True)


def inventory_records(cursor, fetch, *, parallel):
    """Keep the original fetch order. Count transfer time separately per batch."""
    trace = _active()
    return cursor if trace is None else _stream(trace, iter(cursor), fetch, parallel)


def _stream(trace, stream, fetch, parallel):
    while True:
        started = perf_counter_ns()
        transfer = 0
        count = 0
        try:
            for _ in range(fetch):
                before = perf_counter_ns()
                try:
                    row = next(stream)
                except StopIteration:
                    return
                transfer += perf_counter_ns() - before
                count += 1
                yield row
        finally:
            if count:
                # No cursor prefetch or timing of individual record values.
                end = perf_counter_ns()
                _Span("migration.transfer", _parent.get(), start=started).finish(
                    trace, batch_size=count, elapsed_ns=transfer
                )
                if not parallel:
                    _Span("migration.encode", _parent.get(), start=started).finish(
                        trace, batch_size=count, elapsed_ns=end - started - transfer
                    )
