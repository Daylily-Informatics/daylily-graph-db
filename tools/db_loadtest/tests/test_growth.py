"""No database. Index entries here are opaque test labels, never issued IDs."""

import json
import unittest
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tapdb_benchmark import dataset


class GrowthTests(unittest.TestCase):
    def test_wire_time_is_separate_from_graph_revision(self):
        from tapdb_benchmark.analysis import Window
        from tapdb_benchmark.workloads import measure_response

        rec = {"result": "ok"}
        doc = {"label": "café"}
        with patch("tapdb_benchmark.workloads.now", side_effect=[2, 2.125]):
            measure_response(doc, rec)
        self.assertEqual(rec["bytes"], len(json.dumps(doc).encode()))
        self.assertEqual(set(rec), {"result", "bytes", "serialization_ms"})
        window = Window()
        window.add("intended", rec, full=True)
        self.assertEqual(window.export(1)["serialization_ms"], [125] * 3)

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.rt = MagicMock()
        self.rt.state = Path(folder.name)
        self.rt.identity = {"database": "fixture"}
        self.rt.actor.return_value = nullcontext()
        self.index = self.rt.state / "dataset.jsonl"

    def fixture(self, size):
        header = dict(
            format=1, size=size, target=self.rt.identity, boundary="old", shape="tiered"
        )
        with self.index.open("w") as stream:
            stream.write(json.dumps(header) + "\n")
            for i in range(size):
                stream.write(json.dumps([i, f"opaque label {i}"]) + "\n")

    def test_workload_index_keeps_order_and_slices_without_a_python_object_per_row(
        self,
    ):
        self.fixture(100_000)
        rows, boundary = dataset.load(self.rt, 100_000)
        self.assertIsInstance(rows, dataset.IndexedRows)
        self.addCleanup(rows.content.close)
        self.assertEqual(boundary, "old")
        self.assertEqual(len(rows), 100_000)
        self.assertEqual(rows[0], (0, "opaque label 0"))
        self.assertEqual(rows[-1], (99_999, "opaque label 99999"))
        self.assertEqual(
            rows[99:102:2], [(99, "opaque label 99"), (101, "opaque label 101")]
        )
        with self.assertRaises(IndexError):
            _ = rows[len(rows)]

    def test_measured_baseline_uses_the_same_index_as_growth(self):
        self.fixture(10_000)
        rows, _ = dataset.load(self.rt, 10_000)
        self.assertIsInstance(rows, dataset.IndexedRows)
        self.addCleanup(rows.content.close)
        self.assertEqual(rows[765], (765, "opaque label 765"))

    def test_native_batches_cover_each_component_and_end_at_the_requested_size(self):
        for first, last in zip(dataset.TIERS[1:], dataset.TIERS[2:]):
            self.assertEqual((last - first) % 16, 0)
        for size in (10_000_000, 100_000_000):
            dataset._check_size(size, "tiered")
        with self.assertRaises(ValueError):
            dataset._check_size(100_000_001, "tiered")
        with patch.object(
            dataset, "_growth_batch", side_effect=lambda rt, db, start, stop: [start]
        ):
            batches = dataset._growth_rows(self.rt, None, 10000, 10656, 4)
            self.assertEqual(
                list(batches), [[10000], [10160], [10320], [10480], [10640]]
            )

    def test_writers_preserve_existing_labels_and_publish_only_completed_growth(self):
        self.fixture(10_000)

        def batch(rt, db, start, stop):
            return [
                (i, f"opaque label {i}") for i in range(start, min(start + 160, stop))
            ]

        with (
            patch.object(dataset, "_growth_batch", side_effect=batch),
            patch.object(dataset, "HistoryService") as history,
        ):
            history.return_value.capture_boundary.return_value = "new"
            self.assertEqual(
                dataset.populate(self.rt, 100_000, "tiered", pool=4, workers=4),
                (100_000, "new"),
            )
        rows, boundary = dataset.load(self.rt, 100_000)
        self.addCleanup(rows.content.close)
        self.assertEqual(boundary, "new")
        self.assertEqual(
            rows[9999:10001],
            [(9999, "opaque label 9999"), (10000, "opaque label 10000")],
        )
        with patch.object(
            dataset, "_growth_batch", side_effect=RuntimeError("interrupted")
        ):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                dataset.populate(self.rt, 1_000_000, "tiered", pool=4, workers=4)
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            dataset.load(self.rt, 100_000)

    def test_each_sixteen_record_component_uses_the_native_link_api(self):
        db = MagicMock()
        db.session_scope.return_value = nullcontext()

        def record(rt, factory, session, rng, index, **kw):
            return SimpleNamespace(uid=index, euid="opaque label")

        with patch.object(dataset, "_record", side_effect=record):
            group = dataset._growth_batch(self.rt, db, 10000, 10016)
        self.assertEqual(len(group), 16)
        self.assertEqual(self.rt.factory.return_value.link_instances.call_count, 32)
        db.session_scope.assert_called_once_with(commit=True)

    def test_invalid_pool_fails_before_reserving_any_data(self):
        with self.assertRaisesRegex(ValueError, "workers"):
            dataset.populate(self.rt, 100_000, "tiered", pool=2, workers=3)
        self.rt.connect.assert_not_called()

    def test_bulk_and_single_writers_have_identical_input_and_order(self):
        from daylily_tapdb.factory import BatchInstance, BatchLink

        for count in (160, 80):
            db = MagicMock()
            db.session_scope.side_effect = lambda **kwargs: nullcontext()
            writer = MagicMock()
            self.rt.factory.return_value = writer
            specs, links = [], []

            def record(session, *, create_children, **kwargs):
                self.assertFalse(create_children)
                specs.append(BatchInstance(**kwargs))
                return SimpleNamespace(uid=len(specs) - 1, euid="opaque label")

            def link(session, parent, child, relationship_type):
                links.append(BatchLink(parent.uid, child.uid, relationship_type))

            writer.create_instance.side_effect = record
            writer.link_instances.side_effect = link
            ordinary = dataset._growth_batch(self.rt, db, 10_000, 10_000 + count)
            writer.create_batch.return_value = (
                [SimpleNamespace(uid=i, euid="opaque label") for i in range(count)],
                [],
            )
            batches = list(
                dataset._growth_rows(self.rt, db, 10_000, 10_000 + count, 1, bulk=True)
            )
            self.assertEqual(batches, [ordinary])
            self.assertEqual(len(links), 2 * count)
            writer.create_batch.assert_called_once_with(None, specs, links)
            self.assertEqual(db.session_scope.call_count, 2)

    def test_timing_reports_concurrent_wait_separately_from_batch_latency(self):
        from daylily_tapdb.timing import phase

        def write(rt, db, begin, stop):
            with phase("factory.flush_instances"):
                return list(range(begin, min(begin + 160, stop)))

        for workers in (1, 4):
            intervals = []
            with patch.object(dataset, "_bulk_growth_batch", side_effect=write):
                starts = list(
                    dataset._growth_rows(
                        self.rt,
                        None,
                        10_000,
                        20_400,
                        workers,
                        bulk=True,
                        timing=intervals,
                    )
                )
            self.assertEqual(
                [batch[0] for batch in starts], list(range(10_000, 20_400, 160))
            )
            self.assertEqual(len(intervals), 2)
            self.assertEqual(sum(s["added_objects"] for s in intervals), 10_400)
            self.assertEqual(sum(s["added_links"] for s in intervals), 20_800)
            self.assertEqual(sum(s["batches"] for s in intervals), 65)
            for interval in intervals:
                self.assertEqual(interval["group_wait_ms"] is None, workers == 1)
                self.assertEqual(
                    interval["per_batch"]["factory.flush_instances_calls"]["p95"], 1
                )
                self.assertGreater(interval["objects_per_s"], 0)

    def test_growth_options_fail_before_a_load_when_not_applicable(self):
        with self.assertRaisesRegex(ValueError, "10,000"):
            dataset.populate(self.rt, 10_000, "tiered", bulk_growth=True)
        with (
            patch.object(dataset, "InstanceFactory", object),
            self.assertRaisesRegex(RuntimeError, "TapDB 17"),
        ):
            dataset.populate(self.rt, 100_000, "tiered", timing=[])
        self.rt.connect.assert_not_called()

    def test_recovery_population_routes_explicit_bulk_and_timing_flags(self):
        with (
            patch.object(
                dataset,
                "_bulk_growth_batch",
                return_value=[(i, "opaque label") for i in range(16)],
            ) as write,
            patch.object(dataset, "HistoryService") as history,
        ):
            history.return_value.capture_boundary.return_value = "new"
            intervals = []
            self.assertEqual(
                dataset.populate(
                    self.rt, 16, "recovery", bulk_growth=True, timing=intervals
                ),
                (16, "new"),
            )
        self.assertEqual(intervals[0]["end_objects"], 16)
        write.assert_called_once()

    def test_population_cli_keeps_flags_and_intervals_with_configuration(self):
        from tapdb_benchmark import __main__ as cli

        root = self.rt.state
        self.rt.state = root / "private"
        self.rt.engine_type = "local"
        self.rt.issuance_version = 1
        public = root / "aggregate"
        argv = [
            "tapdb_benchmark",
            "--config",
            str(root / "config"),
            "--environment",
            str(root / "deployment"),
            "--out",
            str(public),
            "--state",
            str(self.rt.state),
            "--label",
            "test",
            "--revision",
            "17.0.0",
            "--pool",
            "2",
            "populate",
            "--shape",
            "tiered",
            "--size",
            "100000",
            "--population-workers",
            "2",
            "--bulk-growth",
            "--population-timing",
        ]

        def populate(rt, size, shape, **options):
            self.assertTrue(options["bulk_growth"])
            options["timing"].append({"end_objects": size})
            return size, "boundary"

        with (
            patch("sys.argv", argv),
            patch("tapdb_benchmark.runtime.Runtime", return_value=self.rt),
            patch(
                "tapdb_benchmark.environment.collect",
                return_value={"postgresql_version": "18.6"},
            ),
            patch.object(cli, "version", return_value="17.0.0"),
            patch.object(dataset, "populate", side_effect=populate),
        ):
            self.assertEqual(cli.main(), 0)
        (report,) = public.glob("*.json")
        result = json.loads(report.read_text())
        self.assertTrue(result["parameters"]["bulk_growth"])
        self.assertTrue(result["parameters"]["population_timing"])
        self.assertEqual(result["parameters"]["population_workers"], 2)
        self.assertEqual(
            result["result"]["growth_intervals"], [{"end_objects": 100_000}]
        )

    def test_population_observer_joins_real_batch_spans_by_interval(self):
        from tapdb_benchmark.report import _population_row

        def observe(rt, db, selection, window):
            self.assertEqual(selection, "postgres")
            window["postgresql"] = {"blocks_read": 35, "wait_samples": {"on_cpu": 3}}
            return nullcontext()

        def measured(write, rt, db, begin, stop):
            return list(range(begin, min(begin + 160, stop))), {
                "transaction_ms": 90,
                "session.commit_calls": 1,
                "session.commit_ms": 2,
                "factory.flush_instances_ms": 11,
                "factory.flush_links_ms": 13,
                "factory.flush_instances_statements": 2,
                "factory.flush_links_statements": 3,
            }

        intervals = []
        with (
            patch.object(dataset, "_write_timed", side_effect=measured),
            patch("tapdb_benchmark.runner.telemetry", side_effect=observe) as observer,
        ):
            list(
                dataset._growth_rows(
                    self.rt,
                    None,
                    10000,
                    20400,
                    4,
                    timing=intervals,
                    population_telemetry="postgres",
                )
            )
        self.assertEqual(observer.call_count, 2)
        self.assertEqual(sum(row["commits"] for row in intervals), 65)
        self.assertEqual(sum(row["driver_retries"] for row in intervals), 0)
        self.assertEqual(sum(row["commit_ms"] for row in intervals), 130)
        self.assertEqual(sum(row["flush_ms"] for row in intervals), 65 * 24)
        self.assertEqual(
            sum(row["instance_flush_statements"] for row in intervals), 65 * 2
        )
        self.assertEqual(sum(row["link_flush_statements"] for row in intervals), 65 * 3)
        for row in intervals:
            self.assertIsNone(row["allocation_ms"])
            self.assertEqual(row["phase"], "population")
            self.assertLessEqual(row["started_utc"], row["ended_utc"])
            self.assertGreaterEqual(row["client_cpu_s"], 0)
            self.assertEqual(row["observer_connections"], 1)
            doc = dict(
                run="intervals",
                label="load",
                revision="candidate",
                command="populate",
                pool=4,
                backend="local",
            )
            flat = _population_row(doc, row)
            self.assertEqual(flat["revision"], "candidate")
            self.assertEqual(flat["postgresql_blocks_read"], 35)
            self.assertEqual(flat["per_batch_transaction_ms_p95"], 90)
