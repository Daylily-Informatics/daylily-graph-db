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
