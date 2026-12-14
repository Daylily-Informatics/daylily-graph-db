from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import DateTime, Integer, column, select, table, text, values

from daylily_tapdb import QueryWindow
from daylily_tapdb.audit import query_audit_page, query_audit_trail
from daylily_tapdb.services.integrity_operations import execute_integrity_operation
from tests.test_integrity_v11 import connection, create
from tests.test_integrity_v11 import db as db

END = datetime(2026, 12, 14, 12, tzinfo=UTC)


def test_repeated_wall_hour_and_tenant_join(db):
    # The two occurrences of 01:30 are one elapsed hour apart.
    zone = ZoneInfo("America/Los_Angeles")
    end = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=1)
    bounds = QueryWindow.resolve(until=end, window="1h")
    assert bounds.since == end.replace(fold=0).astimezone(UTC)
    changes = values(
        column("tenant", Integer),
        column("stamp", DateTime(timezone=True)),
        column("seq", Integer),
        name="events",
    ).data(
        [
            (1, bounds.since, 1),
            (1, bounds.since, 2),
            (2, bounds.since, 3),
            (1, bounds.until, 4),
            (1, bounds.since - timedelta(seconds=1), 5),
        ]
    )
    grants = values(column("tenant", Integer), name="allowed").data([(1,)])
    stmt = (
        select(changes.c.seq)
        .select_from(changes.join(grants, changes.c.tenant == grants.c.tenant))
        .order_by(changes.c.seq)
    )
    with connection(db) as conn, conn.session_scope() as session:
        assert session.scalars(stmt.where(bounds.predicate(changes.c.stamp))).all() == [
            1,
            2,
        ]
        deep = QueryWindow.resolve(deep=True, default_window="1h")
        assert session.scalars(stmt.where(deep.predicate(changes.c.stamp))).all() == [
            1,
            2,
            4,
            5,
        ]


def test_window():
    events = table("events", column("ts", DateTime(timezone=True))).alias("ev")
    q = QueryWindow.resolve(
        window="24h", until=END.astimezone(timezone(timedelta(hours=5)))
    )
    assert q == QueryWindow(END - timedelta(days=1), END)
    stmt = select(events).where(q.predicate(events.c.ts))
    assert "ev.ts >=" in str(stmt) and "ev.ts < " in str(stmt)
    assert str(QueryWindow().predicate(events.c.ts)) == "true"
    assert QueryWindow.resolve(default_window="2d", deep=True) == QueryWindow()
    assert QueryWindow.resolve(default_window="7d", since=END) == QueryWindow(END)
    assert QueryWindow.resolve(
        window=timedelta(hours=1), until=END
    ).since == END - timedelta(hours=1)
    relative = QueryWindow.resolve(default_window="1w")
    assert relative.until - relative.since == timedelta(days=7)
    with pytest.raises(TypeError):
        q.predicate(text("arbitrary sql"))
    with pytest.raises(TypeError):
        q.predicate("modified_dt")


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(window="bad"),
        dict(window="0d"),
        dict(window=timedelta(days=-1)),
        dict(window="9999999999w"),
        dict(since=END, window="2d"),
        dict(until=END, deep=True),
        dict(deep="false"),
        dict(since=END, until=END),
        dict(since=datetime(2026, 1, 1)),
    ],
)
def test_bad_window(kwargs):
    with pytest.raises(ValueError):
        QueryWindow.resolve(**kwargs)


def test_audit_windows_and_pages(db):
    with connection(db) as conn, conn.session_scope(commit=True) as session:
        row = create(session, "range")
        euid = row.euid
        for i in range(3):
            row.name = f"range {i}"
            session.flush()
    with connection(db) as conn, conn.session_scope() as session:
        entries = query_audit_trail(session, euid=euid, deep=True)
        assert len(entries) == 4
        first = query_audit_page(session, euid=euid, limit=2, window="1d")
        token = first.next_cursor
        second = query_audit_page(session, euid=euid, cursor=token, limit=2)
        assert second.next_cursor is None and first.until == second.until
        assert [r.audit_uid for r in first.entries + second.entries] == [
            r.audit_uid for r in entries
        ]
        assert not query_audit_trail(session, euid=euid, until=entries[-1].changed_at)
        assert (
            len(query_audit_trail(session, euid=euid, since=entries[-1].changed_at))
            == 4
        )
        assert len(query_audit_trail(session, euid=euid, window="7d")) == 4
        response = execute_integrity_operation(
            session, "audit", dict(paged=True, window="1d", euid=euid, limit=1)
        )
        assert response["next_cursor"]["audit_uid"] == entries[0].audit_uid
        for bad in [
            dict(cursor=token),
            dict(cursor=token, order="asc", euid=euid),
            dict(cursor=token, window="1d"),
            dict(cursor={}),
            dict(cursor=dict(token, audit_uid=-2)),
            dict(limit=0),
        ]:
            with pytest.raises(ValueError):
                query_audit_page(session, **bad)
        with pytest.raises(ValueError):
            query_audit_trail(session, window="1d", cursor=(entries[0].changed_at, 1))
        with pytest.raises(ValueError):
            execute_integrity_operation(session, "audit", dict(paged=1))
