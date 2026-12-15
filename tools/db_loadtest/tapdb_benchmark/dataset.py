"""Native TapDB benchmark fixtures and target-scoped local workload indexes."""

import json
import os
import random
import shutil
import tempfile
from array import array
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime
from itertools import batched
from math import ceil
from mmap import ACCESS_READ, mmap
from pathlib import Path
from time import perf_counter, process_time
from typing import overload

from sqlalchemy import select
from sqlalchemy.orm import Session

from daylily_tapdb.connection import TAPDBConnection
from daylily_tapdb.factory import InstanceFactory
from daylily_tapdb.history import HistoryService
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.sequences import validate_allocator_prefix

from .runtime import Runtime

type Row = tuple[int, str]
TIERS = (1_000, 10_000, 100_000, 1_000_000, 10_000_000, 100_000_000)
SELECTOR_INDEX = "memory-mapped JSONL"


class IndexedRows(Sequence[Row]):
    """One offset per persisted pair. No list of 100 million Python objects.

    Workload threads slice the read-only map by offset instead of sharing a
    cursor. Small slices retain list semantics for batch and graph workloads.
    """

    def __init__(self, content: mmap, offsets: array):
        self.content = content
        self.offsets = offsets

    def __len__(self) -> int:
        return len(self.offsets) - 1

    @overload
    def __getitem__(self, index: int) -> Row: ...

    @overload
    def __getitem__(self, index: slice) -> list[Row]: ...

    def __getitem__(self, index: int | slice) -> Row | list[Row]:
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self)))]
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError(index)
        pair = self.content[self.offsets[index] : self.offsets[index + 1]]
        uid, euid = json.loads(pair)
        return uid, euid


type Dataset = tuple[list[Row] | IndexedRows, str]


def _check_size(size: int, shape: str) -> None:
    if type(size) is not int or size <= 0:
        raise ValueError("Dataset size must be a positive integer")
    if shape == "tiered":
        if size not in TIERS:
            raise ValueError(f"Tiered size must be one of {TIERS}")
    elif shape == "recovery":
        if size % 16:
            raise ValueError("Recovery size must be a multiple of 16")
    else:
        raise ValueError("Dataset shape must be 'tiered' or 'recovery'")


def _read(rt: Runtime, *, size: int | None = None, shape: str | None = None) -> Dataset:
    with (rt.state / "dataset.jsonl").open("rb") as stream:
        header = json.loads(next(stream, "null"))
        if not isinstance(header, dict) or header.get("format") != 1:
            raise ValueError("Unsupported benchmark state format")
        if header.get("target") != rt.identity:
            raise ValueError("State belongs to another TapDB target or runtime scope")
        if "size" not in header or "shape" not in header:
            raise ValueError("Missing dataset size or shape")
        _check_size(header["size"], header["shape"])
        if shape is not None and header["shape"] != shape:
            raise ValueError("Use a separate target and state for each dataset shape")
        if size is not None and header["size"] != size:
            raise ValueError(
                f"Current dataset size is {header['size']}, requested {size}"
            )
        boundary = header.get("boundary")
        if not isinstance(boundary, str) or not boundary:
            raise ValueError("Dataset is missing its captured history boundary")
        # Every measured read uses the same selector path, including the
        # 10k baseline. Only initial population needs to append to a list.
        indexed = size is not None or header["size"] >= 10_000
        offsets = array("Q", [stream.tell()])
        objects = []
        for line in stream:
            item = json.loads(line)
            if (
                not isinstance(item, list)
                or len(item) != 2
                or type(item[0]) is not int
                or not isinstance(item[1], str)
                or not item[1]
            ):
                raise ValueError("Malformed workload index entry")
            if indexed:
                offsets.append(offsets[-1] + len(line))
            else:
                objects.append((item[0], item[1]))
        count = len(offsets) - 1 if indexed else len(objects)
        if count != header["size"]:
            raise ValueError("Workload index length disagrees with its dataset size")
        if indexed:
            return IndexedRows(
                mmap(stream.fileno(), 0, access=ACCESS_READ), offsets
            ), boundary
    return objects, boundary


def load(rt: Runtime, size: int) -> Dataset:
    """Load only the tiered index expected by W-1 through W-8."""
    if (rt.state / "dataset.pending").exists():
        raise RuntimeError("Dataset population is in progress or was interrupted")
    return _read(rt, size=size, shape="tiered")


def code(subtype: str) -> str:
    return f"data/record/{subtype}/1.0"


def templates(path: Path, prefix: str) -> None:
    """Write one local template pack for native operator seeding."""
    prefix = validate_allocator_prefix(prefix)
    records = []
    for subtype, count in (
        ("series", 0),
        ("event", 0),
        ("document", 0),
        ("strip", 8),
        ("plate", 96),
    ):
        layouts = []
        if count:
            layouts.append(
                {
                    "relationship_type": "contains",
                    "child_templates": [
                        {"template_code": code("event"), "count": count}
                    ],
                }
            )
        records.append(
            {
                "name": f"Record {subtype}",
                "polymorphic_discriminator": "generic_template",
                "category": "data",
                "type": "record",
                "subtype": subtype,
                "version": "1.0",
                "instance_prefix": prefix,
                "is_singleton": False,
                "bstatus": "active",
                "json_addl": {
                    "description": f"Record {subtype}",
                    "properties": {},
                    "instantiation_layouts": layouts,
                },
            }
        )
    directory = path / "data"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "records.json").open("x", encoding="utf-8") as stream:
        json.dump({"templates": records}, stream, indent=2)
        stream.write("\n")


def _record(
    rt: Runtime,
    factory: InstanceFactory,
    session: Session,
    rng: random.Random,
    index: int,
    *,
    series: bool,
    rare: bool = False,
) -> generic_instance:
    return factory.create_instance(
        session,
        **_record_spec(rt, rng, index, series=series, rare=rare),
        create_children=False,
    )


def _record_spec(
    rt: Runtime, rng: random.Random, index: int, *, series: bool, rare=False
):
    subtype = "series" if series else ("document" if index % 5 == 0 else "event")
    return dict(
        template_code=code(subtype),
        name=f"Record {index} {'rare-focus' if rare else 'standard'}",
        properties={"payload": rng.randbytes(512).hex()},
        tenant_id=rt.tenant,
    )


def _tier_edges(
    start: int, stop: int, degrees: tuple[int, int]
) -> Iterator[tuple[int, int]]:
    """Reserve both hubs, then fill the two-links-per-record budget locally."""
    for hub, degree in enumerate(degrees, start):
        for i in range(degree):
            yield hub, start + 2 + i
    remaining = 2 * (stop - start) - sum(degrees)
    for gap in (1, 2, 3):
        for i in range(start + 2, stop - gap):
            if i % 32 + gap >= 32:
                continue
            yield i, i + gap
            remaining -= 1
            if not remaining:
                return


def _add_tier(
    rt: Runtime,
    db: TAPDBConnection,
    factory: InstanceFactory,
    objects: list[tuple[int, str]],
    stop: int,
    degrees: tuple[int, int],
) -> None:
    start = len(objects)
    rng = random.Random(765)
    for batch in batched(range(start, stop), 200):
        created = []
        with rt.actor("fixture-create"), db.session_scope(commit=True) as session:
            for index in batch:
                row = _record(
                    rt,
                    factory,
                    session,
                    rng,
                    index,
                    series=index < start + 2,
                    rare=index == 900,
                )
                created.append((row.uid, row.euid))
        objects.extend(created)

    # Only the new block participates. Existing tiers retain their exact degrees.
    for edges in batched(_tier_edges(start, stop, degrees), 200):
        uids = {objects[i][0] for edge in edges for i in edge}
        with rt.actor("fixture-link"), db.session_scope(commit=True) as session:
            query = select(generic_instance).where(generic_instance.uid.in_(uids))
            rows = {row.uid: row for row in session.scalars(query)}
            for parent, child in edges:
                factory.link_instances(
                    session,
                    rows[objects[parent][0]],
                    rows[objects[child][0]],
                    relationship_type="contains",
                )


def _component_edges(offset: int):
    for gap, count in ((1, 15), (2, 14), (3, 3)):
        for i in range(count):
            yield offset + i, offset + i + gap


def _growth_batch(rt: Runtime, db: TAPDBConnection, begin: int, stop: int) -> list[Row]:
    """Persist disjoint 16-node, 32-link components in one native transaction."""
    factory = rt.factory()
    rng = random.Random(765 + begin)
    created: list[Row] = []
    with rt.actor("fixture-growth"), db.session_scope(commit=True) as session:
        for base in range(begin, min(begin + 160, stop), 16):
            nodes = [
                _record(rt, factory, session, rng, i, series=i == base)
                for i in range(base, base + 16)
            ]
            created.extend((row.uid, row.euid) for row in nodes)
            for parent, child in _component_edges(0):
                factory.link_instances(
                    session, nodes[parent], nodes[child], relationship_type="contains"
                )
    return created


def _bulk_growth_batch(
    rt: Runtime, db: TAPDBConnection, begin: int, stop: int
) -> list[Row]:
    """Same fixture and transaction size, explicit TapDB 17 writer."""
    from daylily_tapdb.factory import BatchInstance, BatchLink

    factory = rt.factory()
    rng = random.Random(765 + begin)
    with rt.actor("fixture-growth"), db.session_scope(commit=True) as session:
        specs, links = [], []
        for base in range(begin, min(begin + 160, stop), 16):
            specs.extend(
                BatchInstance(**_record_spec(rt, rng, i, series=i == base))
                for i in range(base, base + 16)
            )
            links.extend(BatchLink(*edge) for edge in _component_edges(base - begin))
        nodes, _ = factory.create_batch(session, specs, links)
        return [(row.uid, row.euid) for row in nodes]


def _write_timed(write, rt, db, begin, stop):
    """Collect native phases on the worker thread. Retain no event stream."""
    from daylily_tapdb.timing import debug_timing

    start = perf_counter()
    with debug_timing(sink=lambda _: None) as trace:
        rows = write(rt, db, begin, stop)
    totals = {"transaction_ms": (perf_counter() - start) * 1000}
    for event in trace.events:
        name = event["phase"]
        if name in {"factory.flush_instances", "factory.flush_links"}:
            key = name + "_statements"
            totals[key] = totals.get(key, 0) + event["statements"]
        for suffix, value in (("_calls", 1), ("_ms", event["duration_ms"])):
            key = name + suffix
            totals[key] = totals.get(key, 0) + value
    return rows, totals


def _summary(values):
    ordered = sorted(values)
    return {
        "mean": sum(values) / len(values),
        **{f"p{p}": ordered[ceil(p * len(values) / 100) - 1] for p in (50, 95, 99)},
    }


def _write_counters(samples):
    """Only native transaction spans observed after a successful worker return."""
    return {
        "commits": sum(s.get("session.commit_calls", 0) for s in samples),
        "driver_retries": 0,  # Growth has no retry loop. Worker errors propagate.
        "commit_ms": sum(s.get("session.commit_ms", 0) for s in samples),
        "flush_ms": sum(
            s.get("factory.flush_instances_ms", 0) + s.get("factory.flush_links_ms", 0)
            for s in samples
        ),
        "instance_flush_statements": sum(
            s.get("factory.flush_instances_statements", 0) for s in samples
        ),
        "link_flush_statements": sum(
            s.get("factory.flush_links_statements", 0) for s in samples
        ),
        # Issuance runs inside a server trigger. Flushes are inclusive.
        "allocation_ms": None,
    }


def _growth_rows(
    rt: Runtime,
    db: TAPDBConnection,
    start: int,
    stop: int,
    workers: int,
    *,
    bulk: bool = False,
    timing: list[dict] | None = None,
    population_telemetry: str | None = None,
) -> Iterator[list[Row]]:
    """Submit bounded groups. Preserve selector order regardless of commit order."""
    ranges = range(start, stop, 160)
    write = _bulk_growth_batch if bulk else _growth_batch

    def run(begin):
        if timing is None:
            return write(rt, db, begin, stop), None
        return _write_timed(write, rt, db, begin, stop)

    first = end = start
    samples, group_waits = [], []
    pool = ThreadPoolExecutor(max_workers=workers) if workers > 1 else nullcontext()
    with pool as executor, ExitStack() as observer:
        for group in batched(ranges, workers):
            if timing is not None and not samples:
                window = {"phase": "population", "observer_connections": 0}
                if population_telemetry == "postgres":
                    from .runner import telemetry

                    observer.enter_context(telemetry(rt, db, "postgres", window))
                    window["observer_connections"] = 1
                window["started_utc"] = datetime.now(UTC).isoformat()
                interval, cpu = perf_counter(), process_time()
            if executor is None:
                results = [run(group[0])]
            else:
                pending = [executor.submit(run, begin) for begin in group]
                if timing is None:
                    for future in pending:
                        yield future.result()[0]
                    continue
                waiting = perf_counter()
                results = [future.result() for future in pending]
                group_waits.append((perf_counter() - waiting) * 1000)
            for rows, stats in results:
                if stats is not None:
                    samples.append(stats)
                    end += len(rows)
                yield rows
            if timing is not None and (end - first >= 10_000 or end == stop):
                elapsed = perf_counter() - interval
                window["client_cpu_s"] = process_time() - cpu
                window["ended_utc"] = datetime.now(UTC).isoformat()
                observer.close()
                timing.append(
                    {
                        **window,
                        **_write_counters(samples),
                        "start_objects": first,
                        "end_objects": end,
                        "added_objects": end - first,
                        "added_links": 2 * (end - first),
                        "objects_per_s": (end - first) / elapsed,
                        "elapsed_s": elapsed,
                        "group_wait_ms": _summary(group_waits) if group_waits else None,
                        "batches": len(samples),
                        "per_batch": {
                            key: _summary([s.get(key, 0) for s in samples])
                            for key in sorted(set().union(*samples))
                        },
                    }
                )
                latency = timing[-1]["per_batch"]["transaction_ms"]
                print(
                    f"Growth {first:,} to {end:,} objects, {(end - first) / elapsed:.2f} objects/s, "
                    f"batch p95 {latency['p95']:.2f} ms, p99 {latency['p99']:.2f} ms",
                    flush=True,
                )
                samples.clear()
                group_waits.clear()
                first = end


def _write_pairs(stream, pairs):
    for pair in pairs:
        stream.write(json.dumps(pair, separators=(",", ":")).encode() + b"\n")


def populate(
    rt: Runtime,
    size: int,
    shape: str,
    *,
    pool: int = 1,
    workers: int = 1,
    bulk_growth: bool = False,
    timing: list[dict] | None = None,
    population_telemetry: str | None = None,
) -> tuple[int, str]:
    """Create or grow one fixture. Commit in batches, publish its index once."""
    _check_size(size, shape)
    if population_telemetry is not None and (
        population_telemetry != "postgres" or timing is None
    ):
        raise ValueError("PostgreSQL population telemetry requires timing")
    if bulk_growth or timing is not None:
        if shape == "tiered" and size <= 10_000:
            raise ValueError(
                "Growth options require tiered growth beyond 10,000 objects or recovery data"
            )
        if not hasattr(InstanceFactory, "create_batch"):
            raise RuntimeError("Growth options require TapDB 17")
    if not 1 <= workers <= pool or (shape != "tiered" and workers != 1):
        raise ValueError(
            "Population workers require tiered data and one pool slot each"
        )
    current = rt.state / "dataset.jsonl"
    pending = rt.state / "dataset.pending"
    factory = rt.factory()
    with rt.connect(pool) as db:
        try:
            fd = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise RuntimeError(
                "Dataset population is in progress or was interrupted"
            ) from exc
        try:
            objects = _read(rt, shape=shape)[0] if current.exists() else []
            if size <= len(objects):
                raise ValueError(
                    f"Population requires growth beyond {len(objects)} records"
                )
        except BaseException:
            # No database writes have begun. Release this attempt's reservation.
            os.close(fd)
            pending.unlink()
            raise

        with (
            os.fdopen(fd, "wb") as stream,
            tempfile.TemporaryFile(dir=rt.state) as rows,
        ):
            # After this point a failed load may have committed partial batches.
            # Keep its pending marker to prevent a duplicate load or stale replay.
            if isinstance(objects, IndexedRows):
                # The source map is private and already validated by _read.
                # Copy its body, preserving existing selector positions.
                with current.open("rb") as old:
                    old.readline()
                    shutil.copyfileobj(old, rows)
                objects.content.close()
            else:
                if shape == "tiered":
                    for stop, degrees in ((1_000, (8, 128)), (10_000, (1024, 8192))):
                        if len(objects) < stop <= size:
                            _add_tier(rt, db, factory, objects, stop, degrees)
                _write_pairs(rows, objects)

            count = len(objects)
            stops = TIERS[2:] if shape == "tiered" else (size,)
            for stop in stops:
                if not count < stop <= size:
                    continue
                for group in _growth_rows(
                    rt,
                    db,
                    count,
                    stop,
                    workers,
                    bulk=bulk_growth,
                    timing=timing,
                    population_telemetry=population_telemetry,
                ):
                    _write_pairs(rows, group)
                    count += len(group)
                    if count == stop or count % 10_000 < len(group):
                        print(
                            f"Committed {count:,} objects and {count * 2:,} links",
                            flush=True,
                        )

            with rt.actor("fixture-history"), db.session_scope() as session:
                boundary = HistoryService(session).capture_boundary()

            header = {
                "format": 1,
                "target": rt.identity,
                "shape": shape,
                "size": size,
                "boundary": boundary,
            }
            stream.write(json.dumps(header, separators=(",", ":")).encode() + b"\n")
            rows.seek(0)
            shutil.copyfileobj(rows, stream)
    pending.replace(current)
    return count, boundary
