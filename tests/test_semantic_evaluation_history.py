"""A current record cannot establish a historical answer before its creation."""

from daylily_tapdb.history import HistoryService
from tests.test_integrity_v11 import connection, create
from tests.test_integrity_v11 import db as db


def test_absent_historical_seed_is_incomplete_even_with_a_current_record(db):
    with connection(db) as conn:
        with conn.session_scope(read_snapshot=True) as session:
            previous = HistoryService(session).capture_boundary()
        with conn.session_scope(commit=True) as session:
            key = create(session, "later result").euid
        with conn.session_scope(read_snapshot=True) as session:
            answer = HistoryService(session).graph_at([key], boundary=previous)
    assert answer["complete"] is False
    assert answer["missing_seeds"] == [key]
    assert answer["nodes"] == [] and answer["edges"] == []
