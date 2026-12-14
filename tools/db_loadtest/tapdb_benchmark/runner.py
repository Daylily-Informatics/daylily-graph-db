"""Closed clients, independent scheduled arrivals and native PostgreSQL telemetry."""

import gzip
import json
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from queue import SimpleQueue
from threading import Event
from time import perf_counter as now

from sqlalchemy import text

from .analysis import findings, summarize
from .dataset import load
from .workloads import Operations, PayloadReads, check_work


def configure(args):
    """Resolve opt-in candidate features before opening a database connection."""
    args.execution = args.tuning = None
    if "W-1/independent" in args.work or "W-1/payload" in args.work:
        if len(args.work) != 1:
            raise ValueError("Run each plain-data comparison arm separately")
    if args.work == ["W-1/independent"]:
        from daylily_tapdb.execution import ExecutionConfig

        if args.execution_processes is None:
            args.execution_processes = "auto"
        args.execution = ExecutionConfig(
            processes=args.execution_processes,
            workers=args.execution_workers,
            total_pool_size=args.pool,
        )
    elif args.execution_workers is not None or args.execution_processes is not None:
        raise ValueError("Execution options require W-1/independent")
    tuned = (
        args.work_mem_kb is not None or args.max_parallel_workers_per_gather is not None
    )
    if "W-1/cold" in args.work and (tuned or args.query_cache_size is not None):
        raise ValueError("Cold connections do not use the configured workload pool")
    if tuned:
        from daylily_tapdb.performance import PostgreSQLTuning

        args.tuning = PostgreSQLTuning(
            work_mem_kb=args.work_mem_kb,
            max_parallel_workers_per_gather=args.max_parallel_workers_per_gather,
        )
    if getattr(args, "processes", None) is not None:
        if (
            args.work != ["W-1/typed"]
            or len(args.clients) != 1
            or args.processes > min(args.pool, args.clients[0])
            or args.tuning is not None
            or args.query_cache_size is not None
        ):
            raise ValueError(
                "--processes requires one untuned W-1/typed closed point and "
                "at least one client and one pool slot per driver process"
            )


def record_processes(stage, pool, parent_cpu, *, execution=None, previous_cpu=0.0):
    """Account for a stage's CPU, including any long-lived library workers."""
    stage["driver_processes"] = 1
    stage["driver_clients"] = [stage["threads"]]
    stage["observer_connections"] = int(stage["telemetry"] == "postgres")
    child_cpu = 0.0
    if execution is None:
        execution = dict(
            processes=1,
            active_processes=1,
            pool_sizes=[pool],
            overflows=[0],
            workers=stage["threads"],
            worker_counts=[stage["threads"]],
        )
    else:
        child_cpu = execution["child_cpu_seconds"] - previous_cpu
    stage["execution"] = execution
    stage["parent_cpu_s"] = round(parent_cpu, 4)
    stage["child_cpu_s"] = round(child_cpu, 4)
    stage["client_cpu_s"] = round(parent_cpu + child_cpu, 4)


def snapshot(rt, conn):
    with rt.actor("capacity-metrics"), conn.session_scope() as s:
        row = (
            s.execute(
                text("""
            SELECT pg_database_size(current_database()) AS db_bytes,
                   temp_bytes, blks_read AS blocks_read, blks_hit AS blocks_hit
            FROM pg_stat_database WHERE datname=current_database()
        """)
            )
            .mappings()
            .one()
        )
        counters = {k: int(v) for k, v in row.items()}
        # Aurora rejects pg_stat_get_wal and requires logical replication
        # for WAL control functions. Only the community series measures LSNs.
        if rt.engine_type != "aurora":
            counters["wal_bytes"] = int(
                s.execute(
                    text("SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), '0/0')")
                ).scalar_one()
            )
        for data in s.execute(
            text("""
            SELECT relname,n_tup_ins,n_tup_upd,n_tup_del,
                   pg_total_relation_size(relid) AS relation_bytes,
                   seq_scan,seq_tup_read,coalesce(idx_scan,0) AS idx_scan,
                   coalesce(idx_tup_fetch,0) AS idx_tup_fetch
            FROM pg_stat_user_tables
            WHERE schemaname=:db_schema AND relname IN
              ('generic_instance','generic_instance_lineage','audit_log','tapdb_history_baseline')
        """),
            {"db_schema": rt.schema},
        ).mappings():
            counters.update(
                {
                    data["relname"] + "_" + k: int(v)
                    for k, v in data.items()
                    if k != "relname"
                }
            )
        return counters


def wait_sampler(rt, conn, done, counts):
    with rt.actor("capacity-waits"):
        while not done.is_set():
            with conn.session_scope() as s:
                for label, count in s.execute(
                    text("""
                    SELECT coalesce(wait_event_type||'/'||wait_event,'on_cpu'),count(*)
                    FROM pg_stat_activity WHERE datname=current_database()
                    AND usename=current_user AND state='active'
                    AND pid<>pg_backend_pid() GROUP BY 1
                """)
                ):
                    counts[label] += count
            done.wait(0.5)


@contextmanager
def telemetry(rt, conn, selection, stage):
    if selection == "client":
        yield
        return
    before = snapshot(rt, conn) if conn is not None else None
    counts = Counter()
    done = Event()
    with rt.connect(1) as observer, ThreadPoolExecutor(1) as pool:
        if conn is None:
            before = snapshot(rt, observer)
        sampling = pool.submit(wait_sampler, rt, observer, done, counts)
        try:
            yield
        finally:
            done.set()
            sampling.result()
        if conn is None:
            after = snapshot(rt, observer)
    if conn is not None:
        after = snapshot(rt, conn)
    stage["postgresql"] = {
        k: v - before[k] for k, v in after.items() if k != "db_bytes"
    }
    stage["postgresql"].update(
        db_bytes=after["db_bytes"],
        wait_samples=dict(counts),
        wal_measurement="unsupported_on_aurora"
        if rt.engine_type == "aurora"
        else "lsn_delta",
    )


def write_samples(path, results):
    with gzip.open(path, "xt", encoding="utf-8", compresslevel=1) as fp:
        while (row := results.get()) is not None:
            fp.write(json.dumps(row, separators=(",", ":")) + "\n")


@dataclass
class Schedule:
    operation: str
    mode: str
    clients: int
    warm: float
    seconds: float
    rates: list
    repeat: int

    def stream(self, ops, results):
        # The clock is a separate process. The next offer never waits for a response.
        jobs = SimpleQueue()

        def worker():
            while (msg := jobs.get()) is not None:
                phase, tick, dispatched = msg
                row = ops.operation(self.operation, tick)
                results.put(dict(row, stage=phase, delay=(dispatched - tick) * 1000))

        schedule = json.dumps([(rate, self.warm + self.seconds) for rate in self.rates])
        origin = None
        phase = -1
        with ThreadPoolExecutor(self.clients) as pool:
            consumers = [pool.submit(worker) for _ in range(self.clients)]
            try:
                with subprocess.Popen(
                    [sys.executable, "-m", "tapdb_benchmark.arrival", schedule],
                    stdout=subprocess.PIPE,
                    text=True,
                ) as clock:
                    for line in clock.stdout:
                        group, sent, actual = line.split()
                        index, tick = int(group), float(sent)
                        if origin is None:
                            origin = tick
                        if index != phase:
                            print(
                                f"Phase {index + 1} of {len(self.rates)} at {self.rates[index]:.3f} offers/s",
                                flush=True,
                            )
                            phase = index
                        jobs.put((index, tick, float(actual)))
                    code = clock.wait()
                    if code:
                        raise subprocess.CalledProcessError(code, clock.args)
            finally:
                for _ in consumers:
                    jobs.put(None)
                for job in consumers:
                    job.result()
        if origin is None:
            raise RuntimeError("The arrival clock emitted no events.")
        return origin

    def closed(self, ops, results, *, origin=None):
        def worker():
            while (tick := now()) < finish:
                row = ops.operation(self.operation, tick)
                results.put(dict(row, stage=0))

        start = now() if origin is None else origin
        if self.mode == "probe":
            for _ in range(self.repeat):
                row = ops.operation(self.operation, now())
                results.put(dict(row, stage=0))
            self.seconds = now() - start
        else:
            finish = start + self.warm + self.seconds
            with ThreadPoolExecutor(self.clients) as pool:
                futures = [pool.submit(worker) for _ in range(self.clients)]
                for job in futures:
                    job.result()
        return start

    def describe(self, args, number, sequence_start):
        return dict(
            number=number,
            op=self.operation,
            tier=args.size,
            threads=self.clients,
            mode=self.mode,
            warm=self.warm,
            telemetry=args.telemetry,
            offset=args.offset,
            sequence_start=sequence_start,
            started_utc=datetime.now(UTC).isoformat(),
        )

    def measure(self, rt, args, ops, number):
        stage = self.describe(args, number, ops.stage_start())
        event_dir = rt.state / "events"
        event_dir.mkdir(mode=0o700, exist_ok=True)
        path = event_dir / f"{args.run}-{number}.jsonl.gz"
        independent = self.operation == "W-1/independent"
        previous_cpu = (
            ops.conn.execution_metadata["child_cpu_seconds"] if independent else 0.0
        )
        results = SimpleQueue()
        print(
            f"Stage {number} · {self.mode} · {self.operation} · {self.clients} clients · pool {args.pool}",
            flush=True,
        )
        with (
            telemetry(rt, ops.conn, args.telemetry, stage),
            ThreadPoolExecutor(1) as writer,
        ):
            logged = writer.submit(write_samples, path, results)
            cpu = time.process_time()
            try:
                if self.mode == "open":
                    start = self.stream(ops, results)
                else:
                    start = self.closed(ops, results)
                completed = now()
            finally:
                results.put(None)
                logged.result()
            parent_cpu = time.process_time() - cpu
            record_processes(
                stage,
                args.pool,
                parent_cpu,
                execution=ops.conn.execution_metadata if independent else None,
                previous_cpu=previous_cpu,
            )
        stage["postgres_version"] = list(
            ops.conn.engine.dialect.server_version_info or ()
        )
        stage["seconds"] = self.seconds
        stage["elapsed_s"] = round(completed - start, 4)
        stage["drain_s"] = round(
            max(0, completed - start - (self.seconds + self.warm) * len(self.rates)), 4
        )
        stage.update(
            summarize(
                path,
                start,
                self.rates,
                self.warm,
                self.seconds,
                self.operation in ("mixed", "mixed-complete", "maintenance"),
            )
        )
        if self.mode == "open":
            stage["findings"] = findings(stage["intervals"], self.warm, self.seconds)
        for row in stage["intervals"]:
            print(
                f"Useful {row['goodput']:.2f}/s · unfinished {row['unfinished']} · "
                f"latency ms p50/p95/p99 {row.get('total', [])} · {row['outcomes']}",
                flush=True,
            )
        return stage


def run(rt, args):
    for work in args.work:
        check_work(work, args.size)
    if getattr(args, "processes", None) is not None and args.processes > 1:
        # No idle parent engine. Each driver owns its exact share of the pool.
        from .drivers import run_drivers

        return run_drivers(rt, args)
    rows, boundary = load(rt, args.size)
    stages = []
    errors = 0
    with rt.connect(
        args.pool,
        execution=args.execution,
        tuning=args.tuning,
        query_cache_size=args.query_cache_size,
    ) as conn:
        if args.work in (["W-1/independent"], ["W-1/payload"]):
            ops = PayloadReads(rt, conn, rows, args.offset)
        else:
            ops = Operations(rt, conn, rows, boundary, args.pool, args.offset, args.run)

        def record(plan):
            nonlocal errors
            result = plan.measure(rt, args, ops, len(stages) + 1)
            errors += sum(result["errors_including_warmup"].values())
            stages.append(result)
            return result

        for work in args.work:
            if args.command == "probe":
                record(Schedule(work, "probe", 1, 0, 0, [None], args.repeat))
                continue
            if args.command in ("closed", "curve"):
                points = [
                    record(
                        Schedule(work, "closed", n, args.warm, args.seconds, [None], 0)
                    )
                    for n in args.clients
                ]
                peak = max(x["intervals"][0]["goodput"] for x in points)
            else:
                peak = args.q
            if args.command in ("open", "curve"):
                if peak <= 0:
                    return dict(
                        stages=stages,
                        exit_code=2,
                        reason="No complete useful throughput for scheduled arrivals",
                    )
                rates = [peak * k for k in args.rates]
                stage = record(
                    Schedule(
                        work, "open", args.workers, args.warm, args.seconds, rates, 0
                    )
                )
                stage.update(q=peak, rate_fractions=args.rates)
    return dict(stages=stages, exit_code=1 if errors else 0)
