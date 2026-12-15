"""Offline measurement contracts for TapDB 18. No service or database calls."""

import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tapdb_benchmark import dataset, predicates


class PredicateTests(unittest.TestCase):
    def test_existing_tier_reaches_the_same_endpoint_at_one_and_eight_hops(self):
        objects = [(i, object()) for i in range(32)]
        with patch.object(predicates, "CombinedSearchRequest", SimpleNamespace):
            cases = list(predicates._cases(objects, "deadbeef" * 128))
        self.assertEqual(len(cases), 20)
        edges = list(dataset._tier_edges(0, 1000, (8, 128)))
        for name, predicate, request in cases:
            if name.startswith("jsonb/"):
                self.assertIsNone(request)
                self.assertEqual(predicate.key, "payload")
                continue
            root = 30 if "/direct/" in name else 16
            self.assertIs(request.root_euid, objects[root][1])
            reached = {root}
            for _ in range(request.max_depth):
                self.assertNotIn(31, reached)
                reached |= {child for parent, child in edges if parent in reached}
            self.assertIn(31, reached)
            self.assertEqual(request.direction, "parent_to_child")
            self.assertEqual(request.relationship_types, ["contains"])

    def test_separate_pagination_and_truncated_traversal(self):
        session = MagicMock()
        session.scalars.return_value.all.return_value = list(range(51))
        term = predicates.PropertyFilter(key="payload", op="exists")
        result = predicates._run(session, "test", None, term, None)
        self.assertEqual(result["returned"], 50)
        self.assertEqual(result["has_next_page"], 1)
        self.assertFalse(result["partial"])
        response = {
            "page": {"returned": 0, "next_cursor": None},
            "items": [],
            "traversal": {
                "truncated": True,
                "reason": "max_depth",
                "visited": 5,
                "edges": 4,
            },
        }
        with patch.object(predicates, "search_combined", return_value=response):
            result = predicates._run(session, "test", None, None, object())
        self.assertEqual(result["partial"], 1)
        self.assertEqual(result["partial_reasons"], ["max_depth"])

    def test_counters_and_timings_are_separate_from_search_results(self):
        rt = MagicMock()
        session = MagicMock()
        session.execute.side_effect = [
            MagicMock(scalar_one=lambda: "deadbeef" * 128),
            [("generic_instance", 1024), ("generic_instance_lineage", 2048)],
        ]
        session.scalars.return_value.all.return_value = [1]
        term = predicates.PropertyFilter(key="payload", op="eq", value="deadbeef" * 128)
        with (
            patch.object(predicates, "_session", return_value=nullcontext(session)),
            patch.object(
                predicates, "configured_graph_tenant_scope", return_value=None
            ),
            patch.object(
                predicates, "_cases", return_value=[("jsonb/rare", term, None)]
            ),
            patch.object(predicates, "perf_counter", side_effect=[1, 1.25, 3, 3.25]),
            patch.object(
                predicates,
                "_table_reads",
                side_effect=[{"instance_seq_rows": 1}, {"instance_seq_rows": 4}] * 2,
            ),
        ):
            storage, cell = predicates.measure_predicates(
                rt, MagicMock(), [(1, object())] * 32, 2
            )
        self.assertEqual(storage["generic_instance_index_bytes"], 1024)
        self.assertEqual(storage["generic_instance_lineage_index_bytes"], 2048)
        self.assertEqual(cell["rows"], 3)
        self.assertEqual(cell["complete_p95_ms"], 250)
        self.assertEqual(cell["complete_calls_per_s"], 4)
        self.assertNotIn("deadbeef", str(cell))
