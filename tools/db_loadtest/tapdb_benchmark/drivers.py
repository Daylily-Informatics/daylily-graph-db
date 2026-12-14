"""Explicit closed-loop driver scaling diagnostic, outside the upgrade score."""

import multiprocessing as mp
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from queue import SimpleQueue
from time import perf_counter as now

from .analysis import summarize
from .dataset import load
from .runner import Schedule, telemetry, write_samples
from .runtime import Runtime
from .workloads import Operations


def split(total, processes):
    base, extra = divmod(total, processes)
    return [base + int(i < extra) for i in range(processes)]


class Sequence:
    """Reserve each position in the global selector stream exactly once."""

    def __init__(self, shared):
        self.shared = shared

    def __next__(self):
        with self.shared.get_lock():
            value = self.shared.value
            self.shared.value = value + 1
            return value


def _driver(pipe, sequence, config, state, plan, pool, size, offset, run, path):
    with pipe:
        rt = Runtime(config, state)
        rows, boundary = load(rt, size)
        with rt.connect(pool) as conn, ThreadPoolExecutor(1) as writer:
            ops = Operations(rt, conn, rows, boundary, pool, offset, run)
            ops.sequence = Sequence(sequence)
            results = SimpleQueue()
            logged = writer.submit(write_samples, path, results)
            try:
                pipe.send("ready")
                origin = pipe.recv()
                cpu = time.process_time()
                plan.closed(ops, results, origin=origin)
                finished = now()
            finally:
                results.put(None)
                logged.result()
            pipe.send((finished, time.process_time() - cpu))


def _join(process):
    process.join()
    code = process.exitcode
    process.close()
    if code != 0:
        raise RuntimeError(f"Benchmark driver exited with code {code}")


def run_drivers(rt, args):
    """One monotonic clock, one observer, one event stream per driver."""
    ctx = mp.get_context("spawn")
    seq = ctx.Value("q", 0)
    pools = split(args.pool, args.processes)
    clients = split(args.clients[0], args.processes)
    plan = Schedule(
        args.work[0], "closed", args.clients[0], args.warm, args.seconds, [None], 0
    )
    folder = rt.state / "events"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    paths = []
    channels = []
    with ExitStack() as stack:
        for i, (pool, count) in enumerate(zip(pools, clients, strict=True)):
            path = folder / f"{args.run}-1-driver{i + 1}.jsonl.gz"
            paths.append(path)
            parent, child = ctx.Pipe()
            worker = ctx.Process(
                target=_driver,
                args=(
                    child,
                    seq,
                    rt.config,
                    rt.state,
                    replace(plan, clients=count),
                    pool,
                    args.size,
                    args.offset,
                    args.run,
                    path,
                ),
            )
            try:
                worker.start()
            finally:
                child.close()
            stack.callback(_join, worker)
            channels.append(stack.enter_context(parent))

        # No client starts before it receives the common origin. Failed child
        # startup closes its pipe, so the controller cannot score a partial run.
        for pipe in channels:
            if pipe.recv() != "ready":
                raise RuntimeError("Driver could not initialize")
        stage = plan.describe(args, 1, 0)
        with telemetry(rt, None, args.telemetry, stage):
            cpu = time.process_time()
            origin = now()
            for pipe in channels:
                pipe.send(origin)
            results = [pipe.recv() for pipe in channels]
            parent_cpu = time.process_time() - cpu

    elapsed = max(end for end, _ in results) - origin
    children = sum(used for _, used in results)
    stage.update(
        driver_processes=args.processes,
        driver_clients=clients,
        observer_connections=int(args.telemetry == "postgres"),
        execution=dict(
            processes=args.processes,
            active_processes=args.processes,
            pool_sizes=pools,
            overflows=[0] * args.processes,
            worker_counts=clients,
            workers=sum(clients),
            start_method="spawn",
        ),
        parent_cpu_s=round(parent_cpu, 4),
        child_cpu_s=round(children, 4),
        client_cpu_s=round(parent_cpu + children, 4),
        seconds=plan.seconds,
        elapsed_s=round(elapsed, 4),
        drain_s=round(max(0, elapsed - plan.warm - plan.seconds), 4),
    )
    stage.update(summarize(paths, origin, plan.rates, plan.warm, plan.seconds, False))
    return {"stages": [stage], "exit_code": int(bool(stage["errors_including_warmup"]))}
