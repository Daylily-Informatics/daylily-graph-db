# Query windows and audit pages

Leave time options out to retain the existing unrestricted time range. Visibility,
soft deletion and service permissions apply on every call. A service chooses
the timestamp and the specific operations that adopt a default.

## Resolve once per request

```python
from sqlalchemy import select
from daylily_tapdb import QueryWindow


def recent_events(authorized_events, *, since=None, until=None, window=None, deep=False):
    bounds = QueryWindow.resolve(
        since=since, until=until, window=window, deep=deep, default_window="7d"
    )
    stamp = authorized_events.c.changed_at
    query = select(authorized_events).where(bounds.predicate(stamp))
    return query.order_by(stamp, authorized_events.c.uid), bounds
```

Here `authorized_events` is a trusted SQLAlchemy selectable that already
restricts the caller's rows. Pass an ORM column or alias to `predicate`,
never a user-supplied SQL string. It returns a SQL expression and leaves the
timestamp column bare. Apply it before sorting and limiting.

| Input | Effective range |
| --- | --- |
| No inputs and no configured default | All authorized timestamps |
| `since` and/or `until` | Inclusive lower bound and exclusive upper bound, independently optional |
| `window="24h"` | 24 elapsed hours ending at the captured UTC instant |
| `window="24h", until=end` | The 24 hours before `end` |
| `deep=True` | All authorized timestamps, overriding the operation's default |

Use aware Python datetimes. JSON requests use ISO 8601 timestamps with an
offset. New bounds normalize to UTC. Windows accept a positive `timedelta`
or a positive whole number followed by `s`, `m`, `h`, `d` or `w`. A day means
24 elapsed hours across daylight-saving changes. Explicit bounds replace
the default. Reject `since` with `window`, empty or reversed ranges, and
`deep=True` with any explicit time option. Deep leaves page size and graph
depth unchanged.

## Continue an audit result

```python
from daylily_tapdb.audit import query_audit_page


def recent_instance_changes(session):
    options = dict(record_table="generic_instance", order="desc", limit=100)
    page = query_audit_page(session, window="24h", **options)
    while True:
        yield from page.entries
        if page.next_cursor is None:
            break
        page = query_audit_page(session, cursor=page.next_cursor, **options)
```

The shared `execute_integrity_operation(session, "audit", payload)` accepts
`{"paged": true, "window": "24h", "order": "desc", "limit": 100}`.
It returns `entries`, `since`, `until`, `order` and `next_cursor`. On continuation
send `paged: true`, the same filters and order, and the returned cursor as
`cursor`. Omit all time options. A cursor binds range, direction and filters
to catch accidental changes. It conveys no permission and cannot enforce
a service's mandatory history policy. Use the current authorized session for
every page. At the maximum size of 10,000 entries a full last page can be
followed by an empty page.

Ordering uses `(changed_at, audit_uid)`, so equal timestamps remain pageable.
The ordering cannot establish commit order. Fixed bounds do not create a database
snapshot across requests. Use an appropriate caller-managed transaction when
the application needs a stable snapshot.

Existing `query_audit_trail` callers still receive a list and can pass their
original timestamp/UID tuple. For a relative window with that cursor specify
the same `until` on each call.

## Choose a service history contract

- For fleet history, apply the predicate only to terminal jobs after access
  checks. Keep active jobs visible regardless of age.
- A state-at-time query needs the previous revision, even if that revision
  predates the display range. Keep the one-sided reads that establish pool
  state and actual labware placement closure.
- Introduce time inputs in the owning service API before adding GUI controls.
  Remove the explicit opt-in to restore the earlier behavior.
