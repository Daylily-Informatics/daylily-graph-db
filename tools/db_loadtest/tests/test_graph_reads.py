"""Offline exercise of diagnostic arm rotation and scoring."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from tapdb_benchmark import graph_reads


class GraphReadDiagnostics(TestCase):
    def test_rotation_preserves_partial_results_and_private_scope(self):
        db, rt = MagicMock(), MagicMock()
        records = [(1, "private selector")] * 1_000
        plans = []

        def project(obj, **kwargs):
            reader = kwargs["lineage_reader"]
            plans.append((reader.endpoint_strategy, reader.reuse_edges))
            reader.page_rows = 17
            return {
                "elements": {"nodes": ["private result"], "edges": []},
                "meta": {
                    "partial": False,
                    "truncated": True,
                    "truncation_reason": "max_depth",
                },
            }

        with (
            patch.object(graph_reads, "_scope", return_value={"tenant_id": ""}),
            patch.object(
                graph_reads, "resolve_object", return_value=(object(), "instance")
            ),
            patch.object(graph_reads, "build_graph_v2_payload", side_effect=project),
        ):
            cells = list(
                graph_reads.measure_graph(
                    rt, db, records, None, SimpleNamespace(repeat=4)
                )
            )
        self.assertEqual(len(cells), 8)
        self.assertEqual(plans[:16:4], list(graph_reads._PLANS))
        self.assertNotIn("private", str(cells))
        for cell in cells:
            self.assertEqual(cell["page_rows"], 17)
            self.assertEqual(cell["complete"], 0)
            self.assertEqual(cell["partial"], 4)
            self.assertEqual(cell["partial_reasons"], {"max_depth": 4})
            self.assertNotIn("total_ms", cell)
        for call in db.session_scope.call_args_list:
            self.assertEqual(call.kwargs, {"read_snapshot": True})

    def test_different_revisions_are_incomparable(self):
        with (
            patch.object(graph_reads, "_scope", return_value={"tenant_id": ""}),
            patch.object(
                graph_reads,
                "_arm",
                side_effect=[({"revision": 1}, {}), ({"revision": 2}, {})],
            ),
        ):
            rows = graph_reads.measure_graph(
                MagicMock(),
                MagicMock(),
                [(1, "private selector")] * 1_000,
                None,
                SimpleNamespace(repeat=1),
            )
            with self.assertRaisesRegex(RuntimeError, "different responses"):
                next(rows)
