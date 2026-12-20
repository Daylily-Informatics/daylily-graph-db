"""Run one explicit deployment, workload size, policy and backend per output."""

import argparse
import json
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from random import Random
from time import perf_counter_ns

from .cases import ROUTES, RULE_VERSION, answers, fixture
from .report import Scenario, decision, summarize

ARMS = ("semantic", "fixed", "projection", "graphdb-off", "graphdb-on")


def positive(text: str) -> int:
    number = int(text)
    if number <= 0:
        raise argparse.ArgumentTypeError("Expected a positive integer")
    return number


def path(text: str) -> Path:
    value = Path(text)
    if not value.is_absolute():
        raise argparse.ArgumentTypeError("Supply an absolute path")
    return value


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pack = commands.add_parser("templates")
    pack.add_argument("--directory", type=path, required=True)
    pack.add_argument("--prefix", required=True)
    measure = commands.add_parser("measure")
    for name in ("config", "environment", "state", "out"):
        measure.add_argument("--" + name, required=True, type=path)
    for name in ("client-revision", "schema-revision", "kit-revision"):
        measure.add_argument("--" + name, required=True)
    measure.add_argument("--arm", choices=ARMS, required=True)
    measure.add_argument("--workload", choices=("proof", "ids"), required=True)
    measure.add_argument("--scope", choices=("full", "restricted"), required=True)
    measure.add_argument("--size", choices=(96, 384), required=True, type=int)
    measure.add_argument("--rounds", required=True, type=positive)
    measure.add_argument("--warmups", required=True, type=positive)
    measure.add_argument("--seed", required=True, type=int)
    measure.add_argument("--graphdb", type=path)
    measure.add_argument("--projection", type=path)
    compare = commands.add_parser("break-even")
    for name in ("demand", "projection", "scenario", "out"):
        compare.add_argument("--" + name, type=path, required=True)
    args = parser.parse_args()
    if args.command == "measure":
        if args.graphdb and not args.arm.startswith("graphdb"):
            parser.error("--graphdb is only valid for a GraphDB arm")
        if args.projection and args.arm != "projection":
            parser.error("--projection is only valid for the PostgreSQL projection")
    return args


def sample(reader, question, index, scope, withdrawals, *, ids_only=False, since=None):
    bound = reader.bound
    f = bound.fixture
    root = bound.nodes[f.root(question, index)].euid
    start = perf_counter_ns() if since is None else since
    response = reader.read(question, root, ids_only=ids_only)
    stop = perf_counter_ns()
    # All arms have now returned their distinct endpoints and requested proof.
    # Even for commit-to-current samples, no answer key work enters the timer.
    answer = reader.for_comparison(question, response)
    expected = answers(f, question, index, scope, withdrawals)
    status = answer.disposition(bound, expected, ids_only=ids_only)
    if since is not None:
        before = answers(f, question, index, scope, withdrawals - 1)
        if status == "complete" and before == expected:
            status = "no_visible_delta"
        elif status in {"incorrect_set", "incorrect_evidence"} and (
            answer.disposition(bound, before, ids_only=False) == "complete"
        ):
            status = "stale"
    return {
        "workload": question + ("_ids" if ids_only else ""),
        "elapsed_ms": (stop - start) / 1e6,
        "status": status, "count": len(answer.ids),
        "partial": answer.partial, "truncated": answer.truncated,
    }


def build(reader, label):
    start = perf_counter_ns()
    reader.rebuild()
    return {"workload": label, "elapsed_ms": (perf_counter_ns() - start) / 1e6,
            "status": "built"}


def schedule(size, warmups, rounds, seed):
    """Same question and root sequence in every arm. IDs run independently."""
    cases = Random(seed)
    order = Random(seed)
    for cycle in range(-warmups, rounds):
        index = cases.randrange(size)
        questions = list(ROUTES)
        order.shuffle(questions)
        for name in questions:
            yield cycle, name, index


def trial(args, rt, graph, projection, samples):
    from .native import populate, withdraw
    from .postgres import FixedSQL, Semantic

    f = fixture(args.size)
    with ExitStack() as stack:
        db = stack.enter_context(rt.connect(1))
        if projection is not None:
            study = projection.bind(rt, db, args.scope, stack)
        if graph is not None:
            infer = args.arm == "graphdb-on"
            http = graph.connect(stack, infer=infer)
        start = perf_counter_ns()
        bound = populate(rt, db, f)
        samples.append({"workload": "create", "elapsed_ms": (perf_counter_ns() - start) / 1e6,
                        "status": "committed"})
        if graph is not None:
            from .graphdb import GraphDB

            reader = GraphDB(rt, db, bound, args.scope, http=http, infer=infer)
        elif projection is not None:
            from .projection import Projection

            reader = Projection(rt, db, bound, args.scope, store=study)
        else:
            backend = {"semantic": Semantic, "fixed": FixedSQL}
            reader = backend[args.arm](rt, db, bound, args.scope)

        materialized = args.arm == "projection" or graph is not None
        if materialized:
            samples.append(build(reader, "initial_build"))

        ids_only = args.workload == "ids"
        for cycle, name, index in schedule(args.size, args.warmups, args.rounds, args.seed):
            row = sample(reader, name, index, args.scope, 0, ids_only=ids_only)
            if cycle >= 0:
                samples.append(row)
            elif row["status"] not in {"complete", "ids_only"}:
                samples.append({**row, "workload": row["workload"] + "_warmup"})
        if ids_only:
            return

        # One correction root, with a visible before-state and no client polling.
        before = sample(reader, "provenance", 0, args.scope, 0)
        samples.append({**before, "workload": "before_correction"})
        for ordinal, label in enumerate(("first", "final"), 1):
            elapsed, commit = withdraw(rt, db, bound, ordinal)
            samples.append({"workload": label + "_commit", "elapsed_ms": elapsed,
                            "status": "committed"})
            if materialized:
                samples.append(build(reader, label + "_rebuild"))
            current = sample(reader, "provenance", 0, args.scope, ordinal, since=commit)
            samples.append({**current, "workload": label + "_current"})
            # Withdrawing an input must leave run membership intact.
            impact = sample(reader, "impact", 0, args.scope, ordinal)
            samples.append({**impact, "workload": label + "_impact"})


def missing_arm(args):
    if args.arm == "semantic" and args.workload == "ids":
        return "The semantic API always supplies evidence"
    if args.arm == "projection" and args.projection is None:
        return "No dedicated PostgreSQL study relation was configured"
    if args.arm.startswith("graphdb") and args.graphdb is None:
        return "No licensed GraphDB comparator was configured"
    return None


def measure(args, stream):
    conditions = {
        "client_revision": args.client_revision, "schema_revision": args.schema_revision,
        "kit_revision": args.kit_revision, "workload": args.workload,
        "protocol": "separate-proof-and-id-series/v1",
        "size": args.size, "scope": args.scope, "seed": args.seed,
        "rounds": args.rounds, "warmups": args.warmups, "rule_version": RULE_VERSION,
        "clients": 1,
    }
    record = {
        "format": "tapdb.semantic-evaluation/v2", "arm": args.arm,
        "started_at": datetime.now(UTC).isoformat(), "conditions": conditions,
        "samples": [],
    }
    missing = missing_arm(args)
    if missing:
        record.update(status="unmeasured", reason=missing, summary={})
        json.dump(record, stream, indent=2)
        return

    try:
        from tools.db_loadtest.tapdb_benchmark.environment import collect
        from tools.db_loadtest.tapdb_benchmark.runtime import Runtime

        graph = projection = None
        if args.graphdb:
            from .graphdb import Settings

            graph = Settings.model_validate_json(args.graphdb.read_bytes())
            record["graphdb"] = {
                "version": graph.version, "edition": graph.edition,
                "license": "operator_declared", "placement": "runner_loopback",
                "ruleset": "empty" if args.arm == "graphdb-off" else "rdfsplus-optimized",
                "use": "fixed_policy_comparator_only",
            }
        if args.projection:
            from .projection import ProjectionSettings

            projection = ProjectionSettings.model_validate_json(args.projection.read_bytes())
            record["projection"] = {
                "placement": "same_nonproduction_database",
                "storage": "study_only_append_by_generation",
                "authorization": "separate_insert_and_select_roles",
            }
        rt = Runtime(args.config, args.state)
        if rt.engine_type not in {"local", "aurora"}:
            raise ValueError("Choose a dedicated local or Aurora writer target")
        conditions.update(engine=rt.engine_type, environment=collect(rt, args.environment))
        record["comparison"] = {
            "authorization": (
                "fixed_at_export" if graph or projection else "runtime_per_read"
            ),
            "policy_changes_measured": False,
            "includes_corrections": args.workload == "proof",
            "transport": "loopback_http" if graph else "postgresql",
        }
        trial(args, rt, graph, projection, record["samples"])
    except Exception as error:
        record["status"] = "unmeasured"
        record["interrupted"] = type(error).__name__
        raise
    finally:
        record["summary"] = summarize(record["samples"])
        json.dump(record, stream, indent=2, allow_nan=False)


def main():
    args = arguments()
    if args.command == "templates":
        from .native import templates

        templates(args.directory, args.prefix)
    elif args.command == "measure":
        with args.out.open("x", encoding="utf-8") as stream:
            measure(args, stream)
    else:
        data = decision(
            json.loads(args.demand.read_bytes()), json.loads(args.projection.read_bytes()),
            Scenario.model_validate_json(args.scenario.read_bytes()),
        )
        with args.out.open("x", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, allow_nan=False)


if __name__ == "__main__":
    main()
