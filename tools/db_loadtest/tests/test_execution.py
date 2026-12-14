"""Offline examples of process splits and shared event windows. No DB or load."""

import gzip
import json
import unittest
from argparse import Namespace
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from tapdb_benchmark.analysis import summarize
from tapdb_benchmark.drivers import Sequence, run_drivers, split
from tapdb_benchmark.runner import configure, record_processes
from tapdb_benchmark.runtime import Runtime
from tapdb_benchmark.workloads import PayloadReads


def options(**edits):
    return Namespace(
        **{
            "pool": 16,
            "work": ["W-1/typed"],
            "clients": [16],
            "execution_processes": None,
            "execution_workers": None,
            "max_parallel_workers_per_gather": None,
            "work_mem_kb": None,
            "query_cache_size": None,
            **edits,
        }
    )


class ExecutionTests(unittest.TestCase):
    def test_candidate_options_create_typed_controls_only_when_requested(self):
        # The offline kit also runs against 16.0.0, which has neither new type.
        execution, tuning = MagicMock(), MagicMock()
        args = options(
            work=["W-1/independent"],
            execution_workers=12,
            work_mem_kb=4096,
            max_parallel_workers_per_gather=0,
        )
        with patch.dict(
            "sys.modules",
            {
                "daylily_tapdb.execution": execution,
                "daylily_tapdb.performance": tuning,
            },
        ):
            configure(args)
        execution.ExecutionConfig.assert_called_once_with(
            processes="auto", workers=12, total_pool_size=16
        )
        tuning.PostgreSQLTuning.assert_called_once_with(
            work_mem_kb=4096, max_parallel_workers_per_gather=0
        )
        self.assertIs(args.execution, execution.ExecutionConfig.return_value)
        self.assertIs(args.tuning, tuning.PostgreSQLTuning.return_value)

    def test_driver_coordinator_shares_one_observer_and_one_origin(self):
        args = options(
            run="drivers",
            processes=2,
            clients=[3],
            pool=5,
            warm=1,
            seconds=3,
            size=10000,
            offset=765,
            telemetry="postgres",
        )
        configure(args)
        channels = [MagicMock(), MagicMock()]
        for i, channel in enumerate(channels):
            channel.__enter__.return_value = channel
            channel.recv.side_effect = ["ready", (104.1, i + 1)]
        with (
            TemporaryDirectory() as directory,
            patch("tapdb_benchmark.drivers.mp.get_context") as get_context,
            patch(
                "tapdb_benchmark.drivers.telemetry", return_value=nullcontext()
            ) as telemetry,
            patch("tapdb_benchmark.drivers.now", return_value=100.0),
            patch("tapdb_benchmark.drivers.time.process_time", side_effect=[3.5, 4.0]),
            patch(
                "tapdb_benchmark.drivers.summarize",
                return_value={"errors_including_warmup": {}},
            ) as reduce,
        ):
            rt = MagicMock(state=Path(directory))
            ctx = get_context.return_value
            ctx.Pipe.side_effect = [(ch, MagicMock()) for ch in channels]
            ctx.Process.return_value.exitcode = 0
            stage = run_drivers(rt, args)["stages"][0]
            rt.connect.assert_not_called()
            telemetry.assert_called_once_with(rt, None, "postgres", stage)
            for channel in channels:
                channel.send.assert_called_once_with(100.0)
            self.assertEqual(len(reduce.call_args.args[0]), 2)
            self.assertEqual(stage["execution"]["pool_sizes"], [3, 2])
            self.assertEqual(stage["driver_clients"], [2, 1])
            self.assertEqual(stage["client_cpu_s"], 3.5)
            self.assertEqual(stage["observer_connections"], 1)

    def test_pooled_controls_keep_release_constructor(self):
        opts = options()
        configure(opts)
        rt = Runtime.__new__(Runtime)
        rt._connection = {"connection_role": "runtime"}
        with patch("tapdb_benchmark.runtime.TAPDBConnection") as cls:
            rt.connect(opts.pool, execution=opts.execution, tuning=opts.tuning)
            cls.assert_called_once_with(
                pool_size=16, max_overflow=0, connection_role="runtime"
            )
            rt.connect(
                opts.pool, tuning="session", execution="pool", query_cache_size=0
            )
            cls.assert_called_with(
                pool_size=16,
                max_overflow=0,
                connection_role="runtime",
                execution="pool",
                tuning="session",
                query_cache_size=0,
            )

    def test_conflicting_diagnostics_rejected_before_launch(self):
        for kwargs in [
            {"processes": 3, "pool": 2},
            {"processes": 3, "clients": [2]},
            {"processes": 2, "clients": [8, 16]},
            {"processes": 2, "work": ["W-1/payload"]},
            {"processes": 2, "query_cache_size": 100},
            {"execution_workers": 4},
            {"execution_processes": "auto"},
            {"work": ["W-1/cold"], "work_mem_kb": 1024},
            {"work": ["W-1/payload", "W-1/independent"]},
        ]:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                configure(options(**kwargs))

    def test_plain_read_arms_use_same_keys_and_distinct_sessions(self):
        values = [object() for _ in range(3)]
        selector = object()
        for name in ("W-1/payload", "W-1/independent"):
            with self.subTest(name=name):
                conn, rt = MagicMock(), MagicMock()
                session = object()
                conn.session_scope.return_value = nullcontext(session)
                ops = PayloadReads(rt, conn, list(enumerate(values)), 1)
                with (
                    patch(
                        "tapdb_benchmark.workloads.selector", return_value=selector
                    ) as select,
                    patch("tapdb_benchmark.workloads.get_object") as read,
                ):
                    row = ops.operation(name, 0.0)
                    self.assertEqual(row["result"], "ok")
                    select.assert_called_once_with(values[1])
                    rt.actor.assert_called_once_with(name)
                    if name == "W-1/payload":
                        read.assert_called_once_with(
                            session, selector, include_deleted=False
                        )
                        conn.read_object.assert_not_called()
                        conn.session_scope.assert_called_once_with(commit=False)
                    else:
                        read.assert_not_called()
                        conn.read_object.assert_called_once_with(
                            selector, include_deleted=False
                        )
                        conn.session_scope.assert_not_called()
                    conn.read_object.side_effect = LookupError("private detail")
                    if name == "W-1/independent":
                        failed = ops.operation(name, 0.0)
                        self.assertEqual(failed["result"], "LookupError")
                        self.assertNotIn("private detail", str(failed))

    def test_layout_and_stage_cpu_do_not_recount_previous_stage(self):
        self.assertEqual(split(16, 3), [6, 5, 5])
        self.assertEqual(split(8, 3), [3, 3, 2])
        shared = MagicMock(value=0)
        first, second = Sequence(shared), Sequence(shared)
        self.assertEqual([next(first), next(second), next(first)], [0, 1, 2])
        stage = dict(threads=16, telemetry="postgres")
        execution = {"processes": 3, "pool_sizes": [6, 5, 5], "child_cpu_seconds": 19.5}
        record_processes(stage, 16, 8, execution=execution, previous_cpu=16)
        self.assertEqual(stage["client_cpu_s"], 11.5)
        self.assertEqual(stage["child_cpu_s"], 3.5)
        self.assertEqual(stage["observer_connections"], 1)
        self.assertEqual(stage["execution"]["pool_sizes"], [6, 5, 5])

    def test_unequal_streams_combine_before_reduction(self):
        # A warm-up arrival completes inside the interval. A later request
        # starts within the interval and drains after it. Only that second
        # request contributes its latency to the measured window.
        with TemporaryDirectory() as directory:
            paths = []
            streams = [
                [(0.9, 0.2)] + [(1.1 + i / 10, 0.01) for i in range(20)],
                [(1.1, 0.04), (3.9, 0.5)],
            ]
            for index, stream in enumerate(streams):
                path = Path(directory) / f"driver-{index}.gz"
                paths.append(path)
                with gzip.open(path, "wt") as out:
                    for tick, duration in stream:
                        event = dict(
                            result="ok",
                            stage=0,
                            intended=tick,
                            started=tick,
                            end=tick + duration,
                            total=duration * 1000,
                            caller_sql_metrics=False,
                        )
                        out.write(json.dumps(event) + "\n")
            measured = summarize(paths, 0, [None], 1, 3, False)["intervals"][0]
            self.assertEqual(measured["useful"], 22)
            self.assertEqual(measured["offers"], 22)
            self.assertEqual(measured["total"], [10, 40, 500])
            self.assertEqual(measured["unfinished"], 1)
            self.assertNotIn("sql", measured)
