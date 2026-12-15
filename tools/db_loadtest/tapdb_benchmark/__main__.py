"""Command-line interface. Public results contain only selected, aggregate fields."""

import json
import math
import os
import platform
import re
import sys
from argparse import ArgumentParser, ArgumentTypeError
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from . import __version__, provenance
from .scoring import DAG_SCORING


def absolute(value):
    p = Path(value)
    if not p.is_absolute():
        raise ArgumentTypeError("Supply an absolute path")
    return p


def positive(value):
    n = int(value)
    if n < 1:
        raise ArgumentTypeError("Use a positive integer")
    return n


def nonnegative(value):
    n = int(value)
    if n < 0:
        raise ArgumentTypeError("Use a nonnegative integer")
    return n


def execution_processes(value):
    return "auto" if value == "auto" else positive(value)


def interval(value):
    seconds = float(value)
    if seconds <= 0 or not math.isfinite(seconds):
        raise ArgumentTypeError("Expected a finite positive number")
    return seconds


def warmup(value):
    seconds = float(value)
    if seconds < 0 or not math.isfinite(seconds):
        raise ArgumentTypeError("Expected a nonnegative warm-up interval")
    return seconds


def public_name(value):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", value):
        raise ArgumentTypeError(
            "Use a public label of letters, digits, dots, hyphens or underscores"
        )
    return value


def main():
    if sys.argv[1:2] == ["growth"]:
        from .growth import growth_cli

        return growth_cli(sys.argv[2:])
    if sys.argv[1:2] == ["matched"]:
        from .matched import matched_cli

        return matched_cli(sys.argv[2:])
    if sys.argv[1:2] == ["report"]:
        from .report import report_cli

        return report_cli(sys.argv[2:])
    if sys.argv[1:2] == ["templates"]:
        from .dataset import templates

        parser = ArgumentParser(prog="python -m tapdb_benchmark templates")
        parser.add_argument(
            "--path", required=True, type=absolute, help="New study pack directory"
        )
        parser.add_argument(
            "--prefix", required=True, help="Explicit assigned template prefix"
        )
        opts = parser.parse_args(sys.argv[2:])
        templates(opts.path, opts.prefix)
        return 0

    from . import auxiliary, dataset, environment, reads, runner, writes
    from .runtime import Runtime

    parser = ArgumentParser(
        description="Benchmark a dedicated TapDB target with explicit configuration.",
        epilog="Standalone actions include templates, report, growth and matched.",
    )
    parser.add_argument(
        "--config", required=True, type=absolute, help="Native private TapDB v4 config"
    )
    parser.add_argument(
        "--environment",
        required=True,
        type=absolute,
        help="Absolute public deployment descriptor for this benchmark",
    )
    parser.add_argument(
        "--state",
        required=True,
        type=absolute,
        help="Private dataset, event streams and receipts",
    )
    parser.add_argument(
        "--out",
        required=True,
        type=absolute,
        help="Separate aggregate result directory",
    )
    parser.add_argument(
        "--label",
        required=True,
        type=public_name,
        help="Public experiment label, no identifiers",
    )
    parser.add_argument(
        "--revision",
        required=True,
        type=public_name,
        help="Tested source SHA or released tag",
    )
    parser.add_argument(
        "--schema-revision",
        type=public_name,
        help="Public source SHA or tag used to provision the schema, if known",
    )
    parser.add_argument(
        "--pool",
        required=True,
        type=positive,
        help="Maximum worker pool, zero overflow",
    )
    provenance.options(parser)
    subs = parser.add_subparsers(required=True, dest="command")
    seed = subs.add_parser(
        "populate", help="Write native objects, links and a history boundary"
    )
    seed.add_argument("--shape", choices=("tiered", "recovery"), required=True)
    seed.add_argument("--size", type=positive, required=True)
    seed.add_argument(
        "--bulk-growth",
        action="store_true",
        help="Use TapDB 17 batch creation for 16-object growth components",
    )
    seed.add_argument(
        "--population-timing",
        action="store_true",
        help="Record TapDB 17 worker and coordinator timing during growth",
    )
    seed.add_argument(
        "--population-telemetry",
        choices=("postgres",),
        help="Sample PostgreSQL activity and I/O during timed growth windows",
    )
    seed.add_argument(
        "--population-workers",
        type=positive,
        default=1,
        help="Independent growth transactions beyond 10,000 tiered objects",
    )
    for mode, detail in (
        ("probe", "Sequential samples"),
        ("closed", "Fixed active client counts"),
        ("open", "Scheduled arrivals with a separate clock"),
        ("curve", "Closed sweep then arrivals at fractions of observed peak"),
    ):
        cmd = subs.add_parser(mode, help=detail)
        cmd.add_argument("--size", type=positive, required=True)
        cmd.add_argument(
            "--work",
            required=True,
            nargs="+",
            help="Workload names listed in README.md",
        )
        cmd.add_argument(
            "--offset", type=int, default=765, help="First key index before striding"
        )
        cmd.add_argument("--telemetry", choices=("client", "postgres"), required=True)
        cmd.add_argument(
            "--execution-processes",
            type=execution_processes,
            help="TapDB independent reads only. Use auto or a process count.",
        )
        cmd.add_argument(
            "--execution-workers",
            type=positive,
            help="Total independent reads across all TapDB processes.",
        )
        cmd.add_argument(
            "--work-mem-kb",
            type=positive,
            help="Request work_mem on candidate workload connections (kB).",
        )
        cmd.add_argument(
            "--query-cache-size",
            type=nonnegative,
            help="SQL statement cache target per engine, zero disables.",
        )
        cmd.add_argument(
            "--max-parallel-workers-per-gather",
            type=nonnegative,
            help="Opt-in PostgreSQL query worker setting, including zero.",
        )
        if mode == "closed":
            cmd.add_argument(
                "--processes",
                type=positive,
                help="Separate W-1/typed driver diagnostic, one client count.",
            )
        if mode == "probe":
            cmd.add_argument("--repeat", type=positive, required=True)
        else:
            cmd.add_argument("--warm", required=True, type=warmup)
            cmd.add_argument("--seconds", required=True, type=interval)
        if mode in ("closed", "curve"):
            cmd.add_argument("--clients", type=positive, nargs="+", required=True)
        if mode in ("open", "curve"):
            cmd.add_argument("--workers", type=positive, required=True)
            cmd.add_argument(
                "--rates",
                type=interval,
                nargs="+",
                required=True,
                help="Multipliers of matched peak Q",
            )
        if mode == "open":
            cmd.add_argument(
                "--q",
                type=interval,
                required=True,
                help="Measured useful operations per second",
            )
        cmd.set_defaults(func=runner.run)
    auxiliary.add_commands(subs)
    reads.add_commands(subs, positive)
    writes.add_commands(subs)
    args = parser.parse_args()
    if getattr(args, "population_telemetry", None) and not args.population_timing:
        parser.error("--population-telemetry requires --population-timing")
    if getattr(args, "func", None) is runner.run:
        runner.configure(args)
    rt = Runtime(args.config, args.state)
    out = args.out.resolve()
    if (
        rt.state.is_relative_to(out)
        or out.is_relative_to(rt.state)
        or args.config.resolve().is_relative_to(out)
    ):
        parser.error(
            "Use a separate aggregate directory outside the private state and config"
        )
    out.mkdir(parents=True, exist_ok=True)
    conditions = environment.collect(
        rt, args.environment, tuning=getattr(args, "tuning", None)
    )
    args.run = uuid4().hex
    header = dict(
        format="tapdb-benchmark/2",
        dag_scoring=DAG_SCORING,
        environment=conditions,
        database_version=conditions["postgresql_version"],
        tool_version=__version__,
        run=args.run,
        started_utc=datetime.now(UTC).isoformat(),
        label=args.label,
        revision=args.revision,
        command=args.command,
        pool=args.pool,
        backend=rt.engine_type,
        schema_revision=args.schema_revision,
        issuance_version=rt.issuance_version,
        pool_overflow=0,
        parameters={
            k: v
            for k, v in vars(args).items()
            if k
            in {
                "size",
                "shape",
                "population_workers",
                "bulk_growth",
                "population_timing",
                "population_telemetry",
                "work",
                "offset",
                "telemetry",
                "warm",
                "seconds",
                "repeat",
                "clients",
                "workers",
                "processes",
                "execution_processes",
                "execution_workers",
                "work_mem_kb",
                "query_cache_size",
                "max_parallel_workers_per_gather",
                "rates",
                "q",
                "fanouts",
                "messages",
                "batch_size",
                "payload_bytes",
                "phase",
                "batches",
                "shared_offset",
            }
            and isinstance(v, (int, float, str, list))
        },
        platform=platform.system(),
        architecture=platform.machine(),
        logical_cpus=os.cpu_count(),
        python=platform.python_version(),
        versions={
            k: version(k)
            for k in ("daylily-tapdb", "meridian-euid", "SQLAlchemy", "psycopg2-binary")
        },
    )
    if args.command in ("probe", "closed", "open", "curve"):
        header["selector_index"] = dataset.SELECTOR_INDEX
    provenance.attribute(header, args)
    start = perf_counter()
    if args.command == "populate":
        intervals = [] if args.population_timing else None
        count, _ = dataset.populate(
            rt,
            args.size,
            args.shape,
            pool=args.pool,
            workers=args.population_workers,
            bulk_growth=args.bulk_growth,
            timing=intervals,
            population_telemetry=args.population_telemetry,
        )
        result = dict(objects=count, links=2 * count, shape=args.shape, exit_code=0)
        if intervals is not None:
            result["growth_intervals"] = intervals
    else:
        result = args.func(rt, args)
    header.update(elapsed_s=round(perf_counter() - start, 5), result=result)
    filename = out / f"{args.label}-{args.run}.json"
    with filename.open("x", encoding="utf-8") as target:
        json.dump(header, target, indent=2, allow_nan=False)
        target.write("\n")
    print(f"Aggregate result {filename}", flush=True)
    return result["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
