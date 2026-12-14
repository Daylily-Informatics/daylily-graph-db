"""Native TapDB benchmark fixtures and target-scoped local workload indexes."""

import json
import os
import random
from collections.abc import Iterator
from itertools import batched
from pathlib import Path

from daylily_tapdb.connection import TAPDBConnection
from daylily_tapdb.factory import InstanceFactory
from daylily_tapdb.history import HistoryService
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.sequences import validate_allocator_prefix
from sqlalchemy import select
from sqlalchemy.orm import Session

from .runtime import Runtime

type Dataset = tuple[list[tuple[int, str]], str]
TIERS = (1_000, 10_000, 100_000, 1_000_000)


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
    with (rt.state / "dataset.jsonl").open(encoding="utf-8") as stream:
        header = json.loads(next(stream, "null"))
        if not isinstance(header, dict) or header.get("format") != 1:
            raise ValueError("Unsupported benchmark state format")
        if header.get("target") != rt.identity:
            raise ValueError("State belongs to another TapDB target or runtime scope")
        _check_size(header.get("size"), header.get("shape"))
        if shape is not None and header["shape"] != shape:
            raise ValueError("Use a separate target and state for each dataset shape")
        if size is not None and header["size"] != size:
            raise ValueError(
                f"Current dataset size is {header['size']}, requested {size}"
            )
        boundary = header.get("boundary")
        if not isinstance(boundary, str) or not boundary:
            raise ValueError("Dataset is missing its captured history boundary")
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
            objects.append((item[0], item[1]))
        if len(objects) != header["size"]:
            raise ValueError("Workload index length disagrees with its dataset size")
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
    subtype = "series" if series else ("document" if index % 5 == 0 else "event")
    return factory.create_instance(
        session,
        code(subtype),
        f"Record {index} {'rare-focus' if rare else 'standard'}",
        properties={"payload": rng.randbytes(512).hex()},
        tenant_id=rt.tenant,
        create_children=False,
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


def _grow(
    rt: Runtime,
    db: TAPDBConnection,
    factory: InstanceFactory,
    objects: list[tuple[int, str]],
    stop: int,
) -> None:
    """Add isolated components of 16 records and 32 directed lineage edges."""
    for begin in range(len(objects), stop, 160):
        rng = random.Random(765 + begin)
        created = []
        with rt.actor("fixture-growth"), db.session_scope(commit=True) as session:
            for base in range(begin, min(begin + 160, stop), 16):
                nodes = [
                    _record(rt, factory, session, rng, i, series=i == base)
                    for i in range(base, base + 16)
                ]
                created.extend((row.uid, row.euid) for row in nodes)
                for gap, count in ((1, 15), (2, 14), (3, 3)):
                    for i in range(count):
                        factory.link_instances(
                            session,
                            nodes[i],
                            nodes[i + gap],
                            relationship_type="contains",
                        )
        objects.extend(created)


def populate(rt: Runtime, size: int, shape: str, *, pool: int = 1) -> Dataset:
    """Create or grow one fixture. Commit in batches, publish its index once."""
    _check_size(size, shape)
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

        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            # After this point a failed load may have committed partial batches.
            # Keep its pending marker to prevent a duplicate load or stale replay.
            if shape == "tiered":
                for stop, degrees in ((1_000, (8, 128)), (10_000, (1024, 8192))):
                    if len(objects) < stop <= size:
                        _add_tier(rt, db, factory, objects, stop, degrees)
                for stop in TIERS[2:]:
                    if len(objects) < stop <= size:
                        _grow(rt, db, factory, objects, stop)
            else:
                _grow(rt, db, factory, objects, size)

            with rt.actor("fixture-history"), db.session_scope() as session:
                boundary = HistoryService(session).capture_boundary()

            header = {
                "format": 1,
                "target": rt.identity,
                "shape": shape,
                "size": size,
                "boundary": boundary,
            }
            stream.write(json.dumps(header, separators=(",", ":")) + "\n")
            for item in objects:
                stream.write(json.dumps(item, separators=(",", ":")) + "\n")
    pending.replace(current)
    return objects, boundary
