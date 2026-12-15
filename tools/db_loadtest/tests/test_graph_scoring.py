"""Offline DAG-v2 scoring cases. No TapDB target or live traffic."""

import unittest
from itertools import product
from unittest.mock import MagicMock, patch

from tapdb_benchmark import reads, report
from tapdb_benchmark.analysis import Window
from tapdb_benchmark.growth import compare
from tapdb_benchmark.scoring import DAG_SCORING, graph_score
from tapdb_benchmark.workloads import Operations
from test_growth_report import sample


def payload(partial, truncated):
    return {
        "meta": {
            "partial": partial,
            "truncated": truncated,
            "blocked_relationships": 2 if partial else 0,
            "truncation_reason": "max_depth+max_nodes" if truncated else None,
        },
        "warnings": [
            {"code": "local_cycle_blocked"},
            {"code": "local_cycle_blocked"},
            {"code": "unavailable_endpoint", "message": "private details"},
        ]
        if partial
        else [],
        "elements": {"nodes": [], "edges": []},
    }


class ScoringTests(unittest.TestCase):
    def test_workload_and_diagnostics_agree_on_all_flag_combinations(self):
        ops = MagicMock(rows=[(1, object())])
        window = Window()
        samples = []
        for i, (partial, truncated) in enumerate(product((False, True), repeat=2)):
            doc = payload(partial, truncated)
            rec = {}
            with (
                patch("tapdb_benchmark.workloads.lookup"),
                patch(
                    "tapdb_benchmark.workloads.build_graph_v2_payload", return_value=doc
                ),
            ):
                Operations.execute(ops, None, "W-3/8/1", None, i, rec)
            self.assertEqual(rec["partial"], int(partial or truncated))
            self.assertEqual(
                rec["partial_reasons"], graph_score(doc)["partial_reasons"]
            )
            self.assertNotIn("private details", str(rec))
            for field in ("intended", "started", "end"):
                window.add(field, dict(rec, result="ok", total=i + 1), full=True)
            samples.append(dict(graph_score(doc), total_ms=i + 1))

        failed = dict(result="RuntimeError", total=100)
        for field in ("intended", "started", "end"):
            window.add(field, failed, full=True)
        row = window.export(2)
        cell = reads._summary("snapshot", samples)
        self.assertEqual(row["partial"], 3)
        self.assertEqual(row["useful"], 1)
        self.assertEqual(row["goodput"], 0.5)
        self.assertEqual(row["total"], [1, 1, 1])
        self.assertEqual(row["partial_ms"], [3, 4, 4])
        self.assertEqual(row["nonuseful_ms"], [100, 100, 100])
        self.assertEqual(
            row["partial_reasons"],
            {
                "blocked_relationships": 2,
                "local_cycle_blocked": 2,
                "unavailable_endpoint": 2,
                "max_depth": 2,
                "max_nodes": 2,
            },
        )
        self.assertEqual(row["partial_reasons"], cell["partial_reasons"])
        self.assertEqual(cell["partial"], 3)
        self.assertEqual(cell["complete_p95_ms"], 1)
        self.assertEqual(cell["partial_p95_ms"], 4)
        self.assertNotIn("total_ms", reads._summary("all-partial", samples[1:]))

    def test_unversioned_aggregates_retain_original_scores(self):
        old = sample(0, work="W-3/8/32")
        stage = old["result"]["stages"][0]
        stage["latency_population"] = "Successful including partial"
        interval = stage["intervals"][0]
        point = report.point(old, stage, interval, 1)
        self.assertEqual(point["dag_scoring"], "historical (unversioned)")
        self.assertEqual(point["useful"], interval["useful"])
        self.assertEqual(point["latency_population"], stage["latency_population"])
        self.assertNotIn("partial_ms_p95", point)
        del stage["latency_population"]
        current = dict(sample(1, work="W-3/8/32"), dag_scoring=DAG_SCORING)
        with self.assertRaisesRegex(ValueError, "different DAG scoring"):
            compare([old, current])

    def test_unknown_diagnostics_do_not_expose_values(self):
        doc = payload(True, True)
        doc["warnings"] = [{"code": "private"}]
        doc["meta"].update(blocked_relationships=0, truncation_reason="private")
        self.assertEqual(
            graph_score(doc),
            {"partial": 1, "partial_reasons": ["partial", "truncated"]},
        )
