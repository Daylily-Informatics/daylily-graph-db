"""Literal search alternatives must yield the same visible rows and pages."""

import pytest
from sqlalchemy import event

from daylily_tapdb.services.object_search import TEXT_STRATEGIES, search_objects
from tests.test_integrity_v11 import connection, create
from tests.test_integrity_v11 import db as db


def test_invalid_strategy_fails_before_database_access():
    with pytest.raises(ValueError, match="text_strategy"):
        search_objects(None, service_name="catalog", text_strategy="auto")


def test_text_strategy_parity_in_runtime_scope(db):
    with connection(db) as conn, conn.session_scope(commit=True) as session:
        keys = [
            create(session, name).euid
            for name in (
                "sample ! Café color 100%_end",
                "sample COLOR 100ABend",
                "sample color only",
            )
        ]
    with connection(db) as conn, conn.session_scope(read_snapshot=True) as session:
        statements = []

        @event.listens_for(session.connection(), "before_cursor_execute")
        def collect(_conn, _cursor, statement, *_args):
            statements.append(statement)

        def page(term, strategy, cursor=""):
            return search_objects(
                session,
                service_name="catalog",
                record_type="instance",
                q=term,
                name_like="sample",
                text_strategy=strategy,
                limit=1,
                cursor=cursor,
            )

        for term, expected in (
            ("CoLoR", keys),
            ("color only", keys[2:]),
            ("absent-fragment", []),
            ("fé", keys[:1]),
            ("Café", keys[:1]),
            ("100%_end", keys[:2]),
            (r"100\%\_end", keys[:1]),
            ("100__end", keys[:2]),
            ("!", keys[:1]),
            ("é", keys[:1]),
            ("%", keys),
        ):
            cursor = ""
            visible = []
            while True:
                response = page(term, "fields", cursor)
                assert " || " not in statements[-1] and "CASE" not in statements[-1]
                for strategy in TEXT_STRATEGIES:
                    if strategy == "fields":
                        continue
                    assert page(term, strategy, cursor) == response
                    if term == "CoLoR":
                        assert (" || " in statements[-1]) == (strategy == "candidate")
                        assert ("CASE" in statements[-1]) == (strategy == "guarded")
                    if term in ("Café", "100%_end", r"100\%\_end"):
                        assert (
                            " || " not in statements[-1]
                            and "CASE" not in statements[-1]
                        )
                visible.extend(item["euid"] for item in response["items"])
                cursor = response["page"]["next_cursor"]
                if not cursor:
                    break
            assert visible == expected
