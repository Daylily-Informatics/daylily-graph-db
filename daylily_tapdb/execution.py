"""Bounded independent reads. A caller-owned transaction never crosses processes."""

from __future__ import annotations

import multiprocessing as mp
import os
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from multiprocessing.connection import Connection
from multiprocessing.context import BaseContext
from threading import Condition
from typing import TYPE_CHECKING, Any, Literal

from meridian_euid.base23 import CodecError

from daylily_tapdb.security_context import (
    Attribution,
    invocation_attribution,
    reset_invocation_attribution,
    set_invocation_attribution,
)

if TYPE_CHECKING:
    from daylily_tapdb.connection import TAPDBConnection
    from daylily_tapdb.performance import PostgreSQLTuning
    from daylily_tapdb.services.object_operations import ObjectSelector


def _positive(name: str, value: int) -> None:
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer")


def _cpu_count() -> int:
    # The process affinity mask, when available, reflects the host's CPU limit.
    if hasattr(os, "sched_getaffinity"):
        count = len(os.sched_getaffinity(0))
    else:
        count = os.cpu_count() or 0
    if not count:
        raise ValueError("Cannot determine CPU count. Specify execution.processes")
    return count


def _split(total: int, processes: int) -> tuple[int, ...]:
    count, extra = divmod(total, processes)
    return tuple(count + (i < extra) for i in range(processes))


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    """Per-process shares of the single budget. Slot zero is the caller."""

    processes: int
    workers: int
    pool_sizes: tuple[int, ...]
    overflows: tuple[int, ...]
    worker_counts: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class ExecutionConfig:
    """Resource limits for independent reads, including the caller process."""

    processes: Literal["auto"] | int = "auto"
    workers: int | None = None
    total_pool_size: int | None = None

    def __post_init__(self) -> None:
        if self.processes != "auto":
            _positive("execution.processes", self.processes)
        if self.workers is not None:
            _positive("execution.workers", self.workers)
        if self.total_pool_size is not None:
            _positive("execution.total_pool_size", self.total_pool_size)

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any]) -> ExecutionConfig:
        if not isinstance(values, Mapping):
            raise ValueError("execution must be a mapping")
        if set(values) - {"processes", "workers", "total_pool_size"}:
            raise ValueError("Unknown execution setting")
        if any(value is None for value in values.values()):
            raise ValueError("Explicit execution settings cannot be null")
        return cls(**values)

    def resolve(self, *, pool_size: int, max_overflow: int) -> ExecutionPlan:
        _positive("pool_size", pool_size)
        if type(max_overflow) is not int or max_overflow < 0:
            raise ValueError("max_overflow must be a finite nonnegative integer")
        total = self.total_pool_size if self.total_pool_size is not None else pool_size
        workers = self.workers if self.workers is not None else total
        processes = (
            min(_cpu_count(), workers, total)
            if isinstance(self.processes, str)
            else self.processes
        )
        if processes > min(workers, total):
            raise ValueError("execution.processes exceeds workers or total_pool_size")
        return ExecutionPlan(
            processes,
            workers,
            _split(total, processes),
            _split(max_overflow, processes),
            _split(workers, processes),
        )


@dataclass(frozen=True, slots=True)
class _Request:
    selector: ObjectSelector
    include_deleted: bool
    attribution: Attribution | None
    tuning: PostgreSQLTuning | None


def _read(connection: TAPDBConnection, request: _Request) -> dict[str, Any]:
    from daylily_tapdb.services.object_operations import get_object

    token = set_invocation_attribution(request.attribution)
    try:
        options = {} if request.tuning is None else {"tuning": request.tuning}
        with connection.session_scope(commit=False, **options) as session:
            result: dict[str, Any] = get_object(
                session, request.selector, include_deleted=request.include_deleted
            )
            return result
    finally:
        reset_invocation_attribution(token)


def _serve(pipe: Connection, connection: TAPDBConnection, started: float) -> None:
    """One in-flight request per pipe. Never serialize traceback or driver state."""
    with pipe:
        while True:
            try:
                request = pipe.recv()
            except EOFError:
                return
            reply: tuple[str, Any]
            try:
                reply = ("ok", _read(connection, request))
            except CodecError as exc:
                reply = ("codec", (exc.code, str(exc).removeprefix(f"{exc.code}: ")))
            except (LookupError, ValueError, RuntimeError) as exc:
                reply = (type(exc).__name__, str(exc))
            except Exception as exc:
                # Driver exceptions can carry statement parameters or credentials.
                reply = ("failure", f"Independent read failed ({type(exc).__name__})")
            pipe.send((time.process_time() - started, *reply))
            # Keep neither attribution nor the last payload on an idle channel.
            del request, reply


def _child_main(channels: list[Connection], kwargs: dict[str, Any]) -> None:
    """Open fresh transport and credentials here. No engine is inherited."""
    from daylily_tapdb.connection import TAPDBConnection

    started = time.process_time()
    try:
        connection = TAPDBConnection(**kwargs)
    except Exception as exc:
        raise RuntimeError(
            f"Independent reader initialization failed ({type(exc).__name__})"
        ) from None
    try:
        with ThreadPoolExecutor(max_workers=len(channels)) as threads:
            futures = [
                threads.submit(_serve, pipe, connection, started) for pipe in channels
            ]
            for future in futures:
                future.result()
    finally:
        connection.close()


class _Child:
    """Spawn on first overlap. Each channel has exactly one owning caller."""

    def __init__(self, context: BaseContext, workers: int, kwargs: dict[str, Any]):
        self.cpu_seconds = 0.0
        self.available: list[Connection] = []
        endpoints: list[Connection] = []
        try:
            for _ in range(workers):
                client, server = context.Pipe()
                self.available.append(client)
                endpoints.append(server)
            self.process = context.get_context().Process(
                target=_child_main, args=(endpoints, kwargs), daemon=True
            )
            self.process.start()
        except BaseException:
            for channel in self.available:
                channel.close()
            raise
        finally:
            for endpoint in endpoints:
                endpoint.close()

    def close(self) -> None:
        # All reads have drained. EOF stops each worker and disposes its engine.
        for channel in self.available:
            channel.close()
        self.process.join()
        self.process.close()


class IndependentReader:
    """Route independent object reads, never ORM sessions, across one execution plan."""

    def __init__(
        self,
        connection: TAPDBConnection,
        *,
        connection_kwargs: Mapping[str, Any],
        plan: ExecutionPlan,
        mp_context: BaseContext | None = None,
    ) -> None:
        if (
            connection.connection_role != "runtime"
            or connection_kwargs.get("connection_role", "runtime") != "runtime"
        ):
            raise ValueError("Independent reads require a runtime connection")
        self._context = mp.get_context("spawn") if mp_context is None else mp_context
        if plan.processes > 1 and self._context.get_start_method() not in {
            "spawn",
            "forkserver",
        }:
            raise ValueError("Independent readers require spawn or forkserver")
        self._kwargs = dict(connection_kwargs)
        self._kwargs.pop("attribution", None)
        self._kwargs.pop("mp_context", None)
        self._kwargs["execution"] = ExecutionConfig(processes=1)
        self._owner_pid = os.getpid()
        self._connection = connection
        self._plan = plan
        self._children: dict[int, _Child] = {}
        self._counts = [0] * plan.processes
        self._condition = Condition()
        self._closing = False
        self._closed = False
        self._broken = False

    def _check_owner(self) -> None:
        if os.getpid() != self._owner_pid:
            raise RuntimeError("Independent reader cannot be inherited across fork")

    @property
    def metadata(self) -> dict[str, Any]:
        """Resolved allocations and most recent per-child cumulative CPU samples."""
        self._check_owner()
        with self._condition:
            plan = self._plan
            return {
                "processes": plan.processes,
                "workers": plan.workers,
                "pool_sizes": plan.pool_sizes,
                "overflows": plan.overflows,
                "worker_counts": plan.worker_counts,
                "active_processes": 0 if self._closed else 1 + len(self._children),
                "start_method": self._context.get_start_method(),
                "child_cpu_seconds": sum(
                    c.cpu_seconds for c in self._children.values()
                ),
            }

    def _reserve(self) -> tuple[int, Connection | None]:
        with self._condition:
            while True:
                if self._closing:
                    raise RuntimeError("Independent reader is closed")
                if self._broken:
                    raise BrokenProcessPool("Independent reader worker failed")
                # A caller may hold a write transaction on this same engine.
                # Waiting for that caller's own last connection would deadlock
                # until pool_timeout. A child uses its independently owned share.
                parent_full = (
                    self._plan.processes > 1
                    and self._counts[0] == 0
                    and self._connection.engine.pool.checkedout()
                    >= self._plan.pool_sizes[0] + self._plan.overflows[0]
                )
                slots = (
                    i
                    for i, n in enumerate(self._counts)
                    if n < self._plan.worker_counts[i] and (i or not parent_full)
                )
                slot = min(slots, key=self._counts.__getitem__, default=None)
                if slot is not None:
                    break
                self._condition.wait()

            channel = None
            if slot:
                if slot not in self._children:
                    if mp.current_process().daemon:
                        raise RuntimeError(
                            "A daemon process cannot start independent workers"
                        )
                    kwargs = dict(
                        self._kwargs,
                        pool_size=self._plan.pool_sizes[slot],
                        max_overflow=self._plan.overflows[slot],
                    )
                    self._children[slot] = _Child(
                        self._context, self._plan.worker_counts[slot], kwargs
                    )
                channel = self._children[slot].available.pop()
            self._counts[slot] += 1
            return slot, channel

    def read_object(
        self,
        selector: ObjectSelector,
        *,
        include_deleted: bool = False,
        tuning: PostgreSQLTuning | None = None,
    ) -> dict[str, Any]:
        """Read an independent payload under fresh attribution and transaction scope."""
        from daylily_tapdb.services.object_operations import ObjectSelector

        self._check_owner()
        if not isinstance(selector, ObjectSelector):
            raise TypeError("Independent reads require an ObjectSelector")
        if type(include_deleted) is not bool:
            raise TypeError("include_deleted must be boolean")
        if tuning is not None:
            from daylily_tapdb.performance import PostgreSQLTuning

            if type(tuning) is not PostgreSQLTuning:
                raise TypeError("tuning must be PostgreSQLTuning")
        attribution = self._connection.attribution
        if attribution is None:
            attribution = invocation_attribution()
        request = _Request(selector.validated(), include_deleted, attribution, tuning)
        slot, channel = self._reserve()
        cpu = 0.0
        try:
            if channel is None:
                return _read(self._connection, request)
            try:
                channel.send(request)
                cpu, result, data = channel.recv()
            except BaseException as exc:
                # After interruption a late response must never reach another
                # caller. Retire the reader rather than reusing that channel.
                with self._condition:
                    self._broken = True
                if not isinstance(exc, (EOFError, OSError)):
                    raise
                raise BrokenProcessPool("Independent reader worker failed") from exc
            if result == "ok":
                payload: dict[str, Any] = data
                return payload
            if result == "codec":
                raise CodecError(*data)
            error = {"LookupError": LookupError, "ValueError": ValueError}
            raise error.get(result, RuntimeError)(data)
        finally:
            with self._condition:
                if channel is not None:
                    child = self._children[slot]
                    child.cpu_seconds = max(child.cpu_seconds, cpu)
                    child.available.append(channel)
                self._counts[slot] -= 1
                self._condition.notify_all()

    def close(self) -> None:
        """Drain accepted reads and shut down children. The parent owns its engine."""
        self._check_owner()
        with self._condition:
            self._closing = True
            self._condition.notify_all()
            self._condition.wait_for(lambda: not any(self._counts))
            # Concurrent closes must wait for the same in-flight reads before
            # the owning connection can dispose the parent engine.
            if self._closed:
                return
            for child in self._children.values():
                child.close()
            self._closed = True
