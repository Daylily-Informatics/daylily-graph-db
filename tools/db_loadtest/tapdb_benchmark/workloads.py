"""TapDB operations used by the local study. Inputs reference real fixture rows."""

import json
import re
from collections import Counter
from datetime import UTC, datetime
from itertools import count
from threading import local
from time import perf_counter as now

from sqlalchemy import event, select

from daylily_tapdb.external_references import (
    ExternalIdentifierTarget,
    ExternalLinkSpec,
    ExternalLinkWrite,
    ExternalReferenceService,
)
from daylily_tapdb.factory import IdentityScope
from daylily_tapdb.history import HistoryService
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.revisions import RevisionConflict
from daylily_tapdb.services.graph_payloads import (
    GraphLineageReader,
    build_graph_v2_payload,
)
from daylily_tapdb.services.object_operations import (
    ObjectSelector,
    get_object,
    resolve_object,
    update_object,
)
from daylily_tapdb.services.object_search import search_objects

from .scoring import graph_score

WORK = re.compile(
    r"W-1/(?:typed|untyped|cold|scope|skew|payload|independent)"
    r"|W-2/(?:exact|untyped|rare|common|absent)"
    r"|W-3/(?:8|128|1024|8192|chain)/(?:0|[1-9][0-9]*)"
    r"|W-4/(?:8|128|1024|8192|chain)/[1-9][0-9]*"
    r"|W-5/(?:new|replay)"
    r"|W-6/(?:(?:0|8|96)(?:/[1-9][0-9]*)?|link|one-prefix|two-prefixes)"
    r"|W-7/(?:hot|disjoint)"
    r"|W-8/(?:same|distinct)/[1-9][0-9]*"
    r"|mixed|mixed-complete|maintenance"
)


def check_work(work, size):
    if not WORK.fullmatch(work):
        raise ValueError("Unknown workload. See the workload table in README.md.")
    if size < 10000 and re.match(r"W-[34]/(?:1024|8192)/", work):
        raise ValueError("This degree requires at least 10000 objects.")
    if work.startswith("W-8/") and int(work.split("/")[2]) > min(size, 1000):
        raise ValueError("Reference batch exceeds the study's disjoint source set.")


def selector(key):
    return ObjectSelector(euid=key, record_type="instance")


def lookup(session, key):
    return resolve_object(session, selector(key))[0]


def code(sub):
    return f"data/record/{sub}/1.0"


def select_op(op, i):
    if op == "maintenance":
        return "W-1/typed" if i % 5 else "W-7/disjoint"
    if op not in ("mixed", "mixed-complete"):
        return op
    index = (7 * i) % 20
    graph = "chain/8" if op == "mixed-complete" else "8/1"
    if index < 8:
        return "W-1/typed"
    if index < 11:
        return "W-2/exact"
    if index < 14:
        return "W-3/" + graph
    if index == 14:
        return "W-4/" + graph
    if index < 17:
        return "W-5/new"
    return ("W-6/8", "W-7/disjoint", "W-8/distinct/1")[index - 17]


class PayloadReads:
    """Equivalent plain-data returns, with timing taken at the call boundary.

    Neither arm counts SQL from the caller thread. An independent worker may
    execute SQL in a different thread or process.
    """

    def __init__(self, rt, conn, rows, offset):
        self.rt = rt
        self.conn = conn
        self.rows = rows
        self.offset = offset
        self.sequence = count()

    def stage_start(self):
        position = next(self.sequence)
        self.sequence = count(position)
        return position

    def operation(self, work, intended):
        begun = now()
        i = next(self.sequence)
        key = self.rows[(i * 1009 + self.offset) % len(self.rows)][1]
        state = "ok"
        try:
            with self.rt.actor(work):
                if work == "W-1/independent":
                    self.conn.read_object(selector(key), include_deleted=False)
                else:
                    with self.conn.session_scope(commit=False) as session:
                        get_object(session, selector(key), include_deleted=False)
        except Exception as exc:
            state = type(exc).__name__
        end = now()
        return dict(
            result=state,
            op=work,
            seq=i,
            intended=intended,
            started=begun,
            end=end,
            queue=(begun - intended) * 1000,
            service=(end - begun) * 1000,
            total=(end - intended) * 1000,
            caller_sql_metrics=False,
        )


def measure_response(doc, rec):
    """Keep wire-size serialization separate from building the graph revision."""
    start = now()
    wire = json.dumps(doc, default=str)
    rec["serialization_ms"] = (now() - start) * 1000
    rec["bytes"] = len(wire)  # json.dumps defaults to ASCII escapes.


class Operations:
    def __init__(self, rt, conn, rows, boundary, pool, offset, run):
        self.rt = rt
        self.conn = conn
        self.rows = rows
        self.boundary = boundary
        self.pool = pool
        self.offset = offset
        self.run = run
        self.sequence = count()
        self.thread = local()
        self.attach(conn)

    def stage_start(self):
        # Called between stages when the previous workers have joined.
        position = next(self.sequence)
        self.sequence = count(position)
        return position

    def attach(self, conn):
        tls = self.thread

        @event.listens_for(conn.engine, "connect")
        def physical(*_):
            if getattr(tls, "sample", None) is not None:
                tls.sample["connects"] += 1

        @event.listens_for(conn.engine, "checkout")
        def checkout(*_):
            tls.checkout = now()

        @event.listens_for(conn.engine, "before_cursor_execute")
        def start_sql(*_):
            tls.sql_start = now()

        @event.listens_for(conn.engine, "after_cursor_execute")
        def end_sql(connection, cursor, sql, *_):
            metrics = getattr(tls, "sample", None)
            if metrics is None:
                return
            elapsed = (now() - tls.sql_start) * 1000
            metrics["sql"] += elapsed
            metrics["stmts"] += 1
            if not tls.ready:
                metrics["context_stmts"] += 1
            else:
                metrics["rows"] += max(0, cursor.rowcount)
                if "FOR UPDATE" in sql:
                    metrics["lock_sql"] += elapsed
                if "generic_instance_lineage" in sql:
                    metrics["edge_rows"] += max(0, cursor.rowcount)

    def operation(self, work, intended):
        begun = now()
        tls = self.thread
        rec = tls.sample = Counter()
        tls.ready = False
        tls.checkout = begun
        i = next(self.sequence)
        op = select_op(work, i)
        n = len(self.rows)
        index = (i * 1009 + self.offset) % n
        if op == "W-1/skew":
            top = n // 100
            index = (
                (i * 1009 + self.offset) % top
                if i % 5
                else top + (i * 1009 + self.offset) % (n - top)
            )
        key = self.rows[index][1]
        cold = op == "W-1/cold"
        writes = op[:3] in ("W-5", "W-6", "W-7", "W-8")
        conn = self.conn
        state = "ok"
        try:
            if cold:
                conn = self.rt.connect(self.pool)
                self.attach(conn)
            with self.rt.actor(op):
                opened = now()
                with conn.session_scope(commit=writes) as session:
                    ready = now()
                    tls.ready = True
                    rec["checkout"] = (tls.checkout - opened) * 1000
                    rec["context"] = (ready - tls.checkout) * 1000
                    if writes:

                        def flush(s, _context):
                            rec["flushes"] += 1
                            rec["new_orm_rows"] += len(s.new)
                            rec["dirty_orm_rows"] += len(s.dirty)

                        event.listen(session, "after_flush", flush)
                    self.execute(session, op, key, i, rec)
                    closing = now()
                rec["close"] = (now() - closing) * 1000
        except RevisionConflict:
            state = "conflict"
        except Exception as exc:
            # Retain outcome class only. ORM exceptions can contain SQL, data and DSNs.
            state = type(exc).__name__
        finally:
            tls.sample = None
            if cold and conn is not self.conn:
                conn.close()
        end = now()
        return dict(
            rec,
            result=state,
            op=op,
            seq=i,
            intended=intended,
            started=begun,
            end=end,
            queue=(begun - intended) * 1000,
            service=(end - begun) * 1000,
            total=(end - intended) * 1000,
        )

    def execute(self, s, op, key, i, rec):
        rt = self.rt
        n = len(self.rows)
        family, mode, *params = op.split("/")
        factory = rt.factory()
        if family == "W-1":
            if mode != "scope":
                resolve_object(
                    s, ObjectSelector(euid=key) if mode == "untyped" else selector(key)
                )
        elif family == "W-2":
            q = {
                "common": "Record",
                "rare": "rare-focus",
                "absent": "absent-fragment",
            }.get(mode, "")
            doc = search_objects(
                s,
                service_name="capacity",
                record_type="all" if mode == "untyped" else "instance",
                euid="" if q else key,
                q=q,
                limit=50,
            )
            rec["items"] = len(doc["items"])
            measure_response(doc, rec)
        elif family in ("W-3", "W-4"):
            key = self.rows[
                {"8": 0, "128": 1, "1024": 1000, "8192": 1001, "chain": n - 8}[mode]
            ][1]
            depth = int(params[0])
            if family == "W-3":
                doc = build_graph_v2_payload(
                    lookup(s, key),
                    record_type="instance",
                    service_id="capacity",
                    depth=depth,
                    max_nodes=250,
                    max_edges=500,
                    lineage_reader=GraphLineageReader(s),
                )
                for name, value in graph_score(doc).items():
                    rec[name] = value
                rec["warnings"] = len(doc["warnings"])
                rows = doc["elements"]
            else:
                doc = HistoryService(s).graph_at(
                    [key], boundary=self.boundary, max_nodes=250, max_depth=depth
                )
                rec["partial"] = int(not doc["complete"])
                if rec["partial"]:
                    rec["partial_reasons"] = ["history_incomplete"]
                rows = doc
            rec["nodes"] = len(rows["nodes"])
            rec["edges"] = len(rows["edges"])
            measure_response(doc, rec)
        elif family == "W-5":
            ident = "replay" if mode == "replay" else f"{self.run}.{i}"
            claim = factory.claim_instance_by_identity(
                s,
                template_code=code("event"),
                identity_key="capacity:" + ident,
                name="Claimed record",
                scope=IdentityScope.TENANT,
                tenant_id=rt.tenant,
                properties={"payload": "x" * 1024},
            )
            rec[claim.outcome.value] += 1
        elif family == "W-6":
            if mode == "link":
                factory.link_instances(
                    s,
                    lookup(s, self.rows[55][1]),
                    lookup(s, self.rows[87 + i % 256][1]),
                    relationship_type=f"study_{self.run}_{i}",
                )
                rec["edges"] = 1
            else:
                if mode in ("one-prefix", "two-prefixes"):
                    alt = mode == "two-prefixes" and i % 2
                    template = "set/generic/generic/1.0" if alt else code("series")
                    children = 0
                    rec["alternate_template"] = int(bool(alt))
                else:
                    template = code({"0": "series", "8": "strip", "96": "plate"}[mode])
                    children = int(mode)
                factory.create_instance(
                    s,
                    template,
                    "Layout record",
                    properties={"payload": "x" * (int(params[0]) if params else 1024)},
                    tenant_id=rt.tenant,
                )
                rec["nodes"] = 1 + children
        elif family == "W-7":
            start = 1500 if n >= 10000 else 16
            key = self.rows[301 if mode == "hot" else start + i % (n - start - 16)][1]
            old = lookup(s, key)
            update_object(
                s,
                selector(key),
                {"name": f"Revised record {self.run} {i}"},
                actor=rt.name,
                dry_run=False,
                expected_revision=old.record_revision,
            )
        elif family == "W-8":
            batch = int(params[0])
            candidates = (
                self.rows[9280:9872] + self.rows[480:888] if n >= 10000 else self.rows
            )
            selected = [uid for uid, _ in candidates[:batch]]
            objects = s.scalars(
                select(generic_instance).where(generic_instance.uid.in_(selected))
            ).all()
            if len(objects) != batch:
                raise LookupError(
                    "One or more requested reference sources are unavailable"
                )
            writes = []
            asserted = datetime.now(UTC)
            for index, source in enumerate(objects):
                suffix = 0 if mode == "same" else index
                target = ExternalIdentifierTarget(
                    "catalog", "record", f"{self.run}_{i}_{suffix}", "tenant", rt.tenant
                )
                spec = ExternalLinkSpec(
                    target,
                    "references",
                    "local-capacity",
                    asserted,
                    "benchmark transaction",
                )
                writes.append(ExternalLinkWrite(source, spec, source.record_revision))
            outcomes = ExternalReferenceService(s).attach_many(writes)
            rec["edges"] = sum(outcome.status == "created" for outcome in outcomes)
            rec["targets"] = batch if mode == "distinct" else 1
        else:
            raise ValueError(f"Unknown workload {op}")
