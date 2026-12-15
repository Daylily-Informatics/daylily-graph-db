"""Offline comparisons of text strategy ordering and result completeness."""

import unittest
from unittest.mock import MagicMock, patch

from tapdb_benchmark import text_search


class TextComparisonTests(unittest.TestCase):
    def test_rotating_arms_compare_whole_pages_without_saving_them(self):
        db, rt = MagicMock(), MagicMock()
        session = db.session_scope.return_value.__enter__.return_value
        session.execute.return_value.one_or_none.return_value = (True, 1234)
        calls = []

        def search(*args, **kwargs):
            cursor = kwargs["cursor"]
            calls.append((kwargs["text_strategy"], cursor))
            return {
                "items": [{"name": "private example"}],
                "page": {"next_cursor": None if cursor else "private cursor"},
            }

        with (
            patch.object(text_search, "_TERMS", [("rare", "private selector")]),
            patch.object(text_search, "search_objects", side_effect=search),
            patch.object(text_search, "perf_counter", side_effect=[0, 0.25] * 18),
            patch.object(
                text_search,
                "_table_reads",
                side_effect=[{"seq_rows": 1}, {"seq_rows": 5}] * 18,
            ),
        ):
            storage, *cells = text_search.measure_text(rt, db, 3)
        self.assertTrue(storage["valid"])
        self.assertEqual(storage["index_bytes"], 1234)
        self.assertEqual(len(cells), 6)
        self.assertEqual([s for s, _ in calls[::6]], ["candidate", "guarded", "fields"])
        self.assertEqual(sum(bool(cursor) for _, cursor in calls), 9)
        self.assertNotIn("private", str(cells))
        for cell in cells:
            self.assertEqual(cell["samples"], 3)
            self.assertEqual(cell["pages_per_s"], 4)
            self.assertEqual(cell["complete_p95_ms"], 250)
            self.assertEqual(cell["seq_rows"], 4)
        for call in db.session_scope.call_args_list:
            self.assertEqual(call.kwargs, {"read_snapshot": True})

    def test_mismatch_stops_instead_of_scoring_different_work(self):
        db = MagicMock()
        session = db.session_scope.return_value.__enter__.return_value
        session.execute.return_value.one_or_none.return_value = None
        with patch.object(
            text_search,
            "_measure_page",
            side_effect=[({"items": [1]}, {}), ({"items": [2]}, {})],
        ):
            rows = text_search.measure_text(MagicMock(), db, 1)
            self.assertFalse(next(rows)["present"])
            with self.assertRaisesRegex(ValueError, "results or pagination"):
                next(rows)
