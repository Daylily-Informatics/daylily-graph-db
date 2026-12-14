"""Offline paired-study fixtures using the same format as the public driver."""

import json
import unittest
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from tapdb_benchmark.matched import PROTOCOL, compare, matched_cli
from test_leaderboard import submission

RELEASE = json.loads(
    (Path(__file__).parents[1] / "releases" / "16.0.0.json").read_text()
)


def arm(number, useful, candidate=False):
    doc = submission(f"trial-{number}", 16, rates=(1,), **PROTOCOL)
    doc["kit_revision"] = "a" * 40
    doc["environment"].update(
        runner_region="us-east-1",
        runner_instance_type="t3.medium",
        database_instance_type="db.t4g.medium",
        work_mem="4MB",
    )
    if candidate:
        doc["revision"] = "b" * 40
        doc["versions"]["daylily-tapdb"] = "16.1.0.dev1"
    else:
        doc.update(RELEASE)
    (stage,) = doc["result"]["stages"]
    stage["threads"] = 16
    stage["driver_processes"] = 1
    stage.update(
        driver_clients=[16],
        observer_connections=1,
        execution={"processes": 1, "active_processes": 1, "pool_sizes": [16]},
        parent_cpu_s=4,
        child_cpu_s=0,
        client_cpu_s=4,
    )
    stage["seconds"] = 300
    stage["started_utc"] = (
        datetime(2026, 12, 14, tzinfo=UTC) + timedelta(minutes=7 * number)
    ).isoformat()
    (row,) = stage["intervals"]
    row.update(
        offers=useful,
        started=useful,
        terminal=useful,
        useful=useful,
        goodput=round(useful / 300, 4),
        outcomes={"ok": useful},
        total=[23, 39.77, 49.52],
        unfinished=16,
    )
    return doc


class PairedStudyTests(unittest.TestCase):
    def setUp(self):
        self.historical = arm(0, 189877)
        self.historical["kit_revision"] = "c" * 40
        self.historical["tool_version"] = "2.0.0"
        self.pairs = [
            (arm(1, 189877), arm(2, 379754, True)),
            (arm(4, 250000), arm(3, 400000, True)),
            (arm(5, 120000), arm(6, 300000, True)),
        ]

    def test_reports_absolute_and_paired_gains_independently(self):
        result = compare(self.historical, self.pairs)
        self.assertEqual(result["median_paired_ratio"], 2)
        self.assertTrue(result["median_at_least_2x"])
        self.assertEqual([r["ratio"] for r in result["pairs"]], [2, 1.6, 2.5])
        self.assertEqual(
            [r["meets_objective"] for r in result["pairs"]], [True, True, False]
        )
        self.assertEqual(result["pairs"][0]["historical_ratio"], 2)
        self.assertEqual(result["pairs"][1]["first"], "candidate")

    def test_compared_arms_must_share_the_same_selector_index(self):
        self.pairs[0][1]["selector_index"] = "memory-mapped JSONL"
        with self.assertRaisesRegex(ValueError, "selector index"):
            compare(self.historical, self.pairs)

    def test_tails_are_part_of_historical_target(self):
        for idx, value in ((1, 39.7701), (2, 49.5201)):
            with self.subTest(idx=idx):
                pairs = deepcopy(self.pairs)
                pairs[0][1]["result"]["stages"][0]["intervals"][0]["total"][idx] = value
                result = compare(self.historical, pairs)
                self.assertFalse(result["pairs"][0]["meets_objective"])
                self.assertTrue(result["median_at_least_2x"])

    def test_incompatible_conditions_cannot_form_a_pair(self):
        for keys, value in [
            (("pool",), 8),
            (("pool_overflow",), 1),
            (("backend",), "aurora"),
            (("schema_revision",), "other"),
            (("tool_version",), "other"),
            (("kit_revision",), "f" * 40),
            (("versions", "meridian-euid"), "other"),
            (("environment", "runner_region"), "us-west-1"),
            (("environment", "runner_instance_type"), "other"),
            (("environment", "database_instance_type"), "other"),
            (("environment", "work_mem"), "16MB"),
            (("parameters", "work"), ["W-1/independent"]),
            (("parameters", "clients"), [8, 16]),
            (("parameters", "work_mem_kb"), 4096),
            (("parameters", "processes"), 2),
            (("result", "stages", 0, "driver_processes"), 2),
            (("result", "stages", 0, "observer_connections"), 2),
            (("result", "stages", 0, "driver_clients"), [8, 8]),
            (("result", "stages", 0, "seconds"), 60),
            (("result", "stages", 0, "sequence_start"), 100),
            (("result", "stages", 0, "warm"), 0),
            (("result", "stages", 0, "intervals", 0, "seconds"), 60),
            (("result", "stages", 0, "intervals", 0, "partial"), 1),
            (("result", "stages", 0, "errors_including_warmup"), {"error": 1}),
            (("revision",), "d" * 40),
        ]:
            with self.subTest(field=keys):
                pairs = deepcopy(self.pairs)
                part = pairs[1][1]
                for key in keys[:-1]:
                    part = part[key]
                part[keys[-1]] = value
                with self.assertRaises(ValueError):
                    compare(self.historical, pairs)

    def test_order_and_identity(self):
        with self.assertRaisesRegex(ValueError, "three"):
            compare(self.historical, self.pairs[:2])
        self.pairs[1][0]["result"]["stages"][0]["started_utc"] = self.pairs[1][1][
            "result"
        ]["stages"][0]["started_utc"]
        with self.assertRaisesRegex(ValueError, "AB / BA / AB"):
            compare(self.historical, self.pairs)
        self.pairs[1][0]["run"] = self.pairs[0][0]["run"]
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            compare(self.historical, self.pairs)

    def test_cli_emits_scores_with_linked_capture_configuration(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            historical = root / "aggregates.json"
            dest = root / "report"
            historical.write_text(json.dumps([arm(9, 1), self.historical]))
            argv = [
                "--historical",
                str(historical),
                "--historical-run",
                self.historical["run"],
                "--dest",
                str(dest),
            ]
            for pair in self.pairs:
                argv.append("--pair")
                for d in pair:
                    path = root / (d["run"] + ".json")
                    path.write_text(json.dumps(d))
                    argv.append(str(path))
            self.assertEqual(matched_cli(argv), 0)
            scores = json.loads((dest / "matched.json").read_text())
            configurations = json.loads((dest / "configurations.json").read_text())
            self.assertEqual(len(configurations), 7)
            html = (dest / "index.html").read_text()
            for row in scores["pairs"]:
                for side in ("baseline", "candidate"):
                    item = row[side]
                    config = configurations[item["run"]]
                    self.assertEqual(config["kit_revision"], item["kit_revision"])
                    self.assertEqual(config["revision"], item["revision"])
                    self.assertIn(f"href='leaderboard.html#{item['run']}-1-1'", html)
            self.assertIn("Median paired throughput ratio", html)
