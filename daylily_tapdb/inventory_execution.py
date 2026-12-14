"""Experimental, opt-in CPU scheduling for inventory capture only."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from daylily_tapdb.timing import phase

if TYPE_CHECKING:
    from concurrent.futures import Future, ProcessPoolExecutor

DEFAULT_ROWS_PER_FETCH = 256
DEFAULT_AUDIT_ROWS_PER_FETCH = 64


def _prepare(encode: Callable, rows: list[tuple], args: tuple) -> list[Any]:
    # Report a malformed row at its position. An error later in this chunk
    # must not hide an earlier duplicate or receipt-size error in the owner.
    results: list[Any] = []
    try:
        results.extend(encode(rows, *args))
    except Exception as exc:
        results.append(exc)
    return results


@dataclass(frozen=True)
class _Execution:
    rows_per_fetch: int
    audit_rows_per_fetch: int
    workers: int
    pool: ProcessPoolExecutor | None

    def ordered(
        self,
        cursor: Iterable,
        encode: Callable,
        *args: Any,
        limits: Any,
        processed_rows: int,
        audit: bool = False,
    ) -> Iterator[tuple]:
        """Only this iterator consumes the owner's cursor. Each task gets plain tuples."""
        if self.pool is None:
            raise RuntimeError("Parallel preparation requires an inventory worker pool")
        fetch = self.audit_rows_per_fetch if audit else self.rows_per_fetch
        chunk_rows = max(1, fetch // self.workers)
        pending: deque[tuple[list[tuple], Future[list[Any]]]] = deque()

        def oldest() -> Iterator[tuple]:
            source, future = pending.popleft()
            with phase("migration.wait_for_encoding", batch_size=len(source)):
                results = future.result()
            for item, prepared in zip(source, results, strict=True):
                if isinstance(prepared, Exception):
                    raise prepared
                yield *item, prepared

        chunk: list[tuple] = []
        chunk_bytes = source_bytes = 0
        try:
            for record in cursor:
                item = tuple(record)
                raw = item[0]
                size = len(raw) if raw.isascii() else len(raw.encode("utf-8"))
                processed_rows += 1
                source_bytes += size
                over_limit = (
                    processed_rows > limits.max_rows
                    or size > limits.max_row_bytes
                    or (audit and source_bytes > limits.max_audit_source_bytes)
                )
                # Reuse the row allowance to limit bytes in a single IPC task.
                # A small allowance changes chunking, never receipt admission.
                if chunk and (
                    over_limit
                    or len(chunk) >= chunk_rows
                    or chunk_bytes + size > limits.max_row_bytes
                ):
                    pending.append(
                        (chunk, self.pool.submit(_prepare, encode, chunk, args))
                    )
                    chunk, chunk_bytes = [], 0
                    if len(pending) == self.workers:
                        yield from oldest()
                if over_limit:
                    while pending:
                        yield from oldest()
                    # Leave diagnostics and their row-specific counters to the
                    # native capture loop. Do not send this row to a worker.
                    yield *item, None
                    return
                chunk.append(item)
                chunk_bytes += size
            if chunk:
                pending.append((chunk, self.pool.submit(_prepare, encode, chunk, args)))
            while pending:
                yield from oldest()
        finally:
            for _, future in pending:
                future.cancel()


_current: ContextVar[_Execution | None] = ContextVar(
    "inventory_execution", default=None
)


def current_execution() -> _Execution | None:
    return _current.get()


@contextmanager
def inventory_execution(
    *, rows_per_fetch: int = 4096, audit_rows_per_fetch: int = 1024, workers: int = 1
) -> Iterator[None]:
    """Reuse a spawn pool within the capture scope. One worker means inline."""
    for name, number in (
        ("rows_per_fetch", rows_per_fetch),
        ("audit_rows_per_fetch", audit_rows_per_fetch),
        ("workers", workers),
    ):
        if type(number) is not int or number < 1:
            raise ValueError(f"{name} must be a positive integer")
    pool = None
    if workers > 1:
        from concurrent.futures import ProcessPoolExecutor
        from multiprocessing import get_context

        pool = ProcessPoolExecutor(max_workers=workers, mp_context=get_context("spawn"))
    token = _current.set(
        _Execution(rows_per_fetch, audit_rows_per_fetch, workers, pool)
    )
    try:
        yield
    finally:
        _current.reset(token)
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
