"""Offline size-series checks, including adverse and incomplete read windows."""

import json
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from tapdb_benchmark.growth import SIZES, compare, growth_cli
from test_matched import arm


def sample(index, rate=100, p95=10, work="W-1/typed"):
    doc = arm(index, rate * 300, True)
    size = SIZES[index]
    doc["parameters"].update(size=size, work=[work])
    stage = doc["result"]["stages"][0]
    stage.update(tier=size, op=work)
    interval = stage["intervals"][0]
    interval.update(total=[p95 / 2, p95, p95 * 1.3], backlog_delta=0)
    half = dict(
        interval,
        seconds=150,
        started=150 * rate,
        terminal=150 * rate,
        offers=150 * rate,
        useful=150 * rate,
    )
    interval["halves"] = [half, deepcopy(half)]
    return doc


class GrowthReportTests(unittest.TestCase):
    def test_reports_bounds_and_repeated_latency_independently(self):
        docs = [sample(0), sample(1, 80, 17), sample(2, 51, 20), sample(3, 43, 29)]
        result = compare(reversed(docs))["workloads"]["W-1/typed"]
        self.assertEqual(result["rate_drop"], [10000, 100000])
        self.assertEqual(result["latency"], [100000, 1000000])
        self.assertIsNone(result["capacity"])
        self.assertIsNone(result["first_incomplete"])
        self.assertAlmostEqual(result["points"][1]["change_pct"], -20)
        short = compare(docs[:3])["workloads"]["W-1/typed"]
        self.assertIsNone(short["latency"])

    def test_one_bad_half_does_not_create_a_warning(self):
        last = sample(1, 75, 21)
        last["result"]["stages"][0]["intervals"][0]["halves"][1]["goodput"] = 90
        one = compare([sample(0), last])["workloads"]["W-1/typed"]
        self.assertIsNone(one["rate_drop"])

    def test_no_complete_results_remain_visible_instead_of_fabricated_latency(self):
        doc = sample(1, 0)
        interval = doc["result"]["stages"][0]["intervals"][0]
        interval.update(total=[], unexpected=20)
        for half in interval["halves"]:
            half.update(total=[], unexpected=10, started=10)
        result = compare([sample(0), doc])["workloads"]["W-1/typed"]
        self.assertEqual(result["capacity"], [10000, 100000])
        self.assertEqual(result["first_incomplete"], 100000)
        self.assertIsNone(result["points"][-1]["p95_ms"])

    def test_missing_or_mixed_conditions_and_duplicate_tiers(self):
        with self.assertRaisesRegex(ValueError, "selector_index"):
            compare([sample(0), dict(sample(1), selector_index="memory-mapped JSONL")])
        for change in (
            {"revision": "different"},
            {"environment": {}},
            {"pool": 8},
            {"release_tag": "different"},
            {"kit_revision": "different"},
        ):
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(ValueError, "different"),
            ):
                compare([sample(0), dict(sample(1), **change)])
        with self.assertRaisesRegex(ValueError, "consecutive"):
            compare([sample(0), sample(2)])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            compare([sample(0), sample(0)])

    def test_local_report_preserves_configs_and_labels_every_plot(self):
        docs = [sample(i) for i in range(5)]
        graph = sample(0, work="W-3/8/32")
        graph["run"] = "graph"
        stage = graph["result"]["stages"][0]
        stage.update(
            client_cpu_s=450,
            elapsed_s=360,
            postgresql={"generic_instance_seq_tup_read": 240},
        )
        stage["intervals"][0].update(partial=1, nodes=[25, 35, 50], stmts=[11, 20, 30])
        docs.append(graph)
        with TemporaryDirectory() as workspace:
            src = Path(workspace) / "source.json"
            src.write_text(json.dumps(docs))
            dest = Path(workspace) / "view"
            growth_cli(
                ["--inputs", str(src), "--dest", str(dest), "--title", "Example"]
            )
            result = json.loads((dest / "growth.json").read_text())["workloads"]
            self.assertIsNone(result["W-1/typed"]["rate_drop"])
            self.assertEqual(result["W-3/8/32"]["first_incomplete"], 10_000)
            point = result["W-3/8/32"]["points"][0]
            self.assertEqual(point["nodes_p50"], 25)
            self.assertEqual(point["statements_p50"], 11)
            self.assertEqual(point["client_cpu_cores"], 1.25)
            self.assertEqual(point["instance_scan_rows"], 240)
            self.assertIsNone(point["temp_bytes"])
            html = (dest / "index.html").read_text()
            self.assertIn("No sustained signal through 100,000,000 objects", html)
            self.assertIn("leaderboard.html#graph-1-1", html)
            self.assertIn("Selector method unrecorded", html)
            self.assertIn("Typed lookup · Throughput (operations/s)", html)
            self.assertIn("Typed lookup · p95 latency (ms)", html)
            self.assertEqual(html.count("Populated objects (count, log scale)"), 2)
            self.assertIn("trial-4", (dest / "growth.csv").read_text())
