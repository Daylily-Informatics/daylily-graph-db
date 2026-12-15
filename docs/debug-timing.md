# Find slow TapDB operations

Timing is off by default. Enable it around one authorized operation to keep the
measurement paired with the request. No diagnostic query or audit write is
needed. Use trusted, local sinks and restrict access to timing logs.

```python
from daylily_tapdb import debug_timing
from daylily_tapdb.services.object_operations import ObjectSelector


def profile_reads(connection, instance_uids):
    selectors = [ObjectSelector(record_type="instance", uid=u) for u in instance_uids]
    with debug_timing(sample_rate=1.0) as trace:
        rows = connection.read_objects(selectors)
    return rows, trace.report()
```

`read_objects` returns results in input order, including duplicates, in one
caller transaction. Adjacent typed selectors for the same table and key
share a query in groups of up to 1,000. Place related selectors together to
reduce round trips. An untyped EUID still checks all three tables for ambiguity.
A missing or inaccessible record fails the call. Within a group, repeated
selectors now observe the same row in one statement. The transaction can
still see committed changes between statements under READ COMMITTED.

Use `get_object(session, selector)` for reads that depend on uncommitted
writes. Use `read_object` for independently scheduled work with a fresh
transaction per call. Report grouped throughput separately from single reads.
See [pool and worker allocation](runtime-and-cli.md).

## Select a destination

- `debug_timing(sink=events.append, sample_rate=0.05)` samples whole scopes
  with a probability of 5%. Supply a list named `events` or another trusted
  callable. With no sink the logger `daylily_tapdb.timing` emits at INFO.
  A failed sink does not change the operation result.
- For a long operation pass `retain_events=False` and stream to a sink or
  logger. This avoids retaining one record per event in memory. Report
  percentiles from the destination in that mode. The CLI and automatic
  runtime session tracing use this streaming mode.
- `TAPDBConnection(debug_timing=True)` or `target.debug_timing: true` enables
  scoped runtime session diagnostics. Disable that setting when sampling a
  Python scope. Child processes own separate contexts. A parent dispatch
  measures caller wait and cannot identify a remote worker's CPU time.
- Add `--debug-timing` to `objects get`, `objects search` or
  `db schema migrate` for newline-delimited JSON events on stderr alongside
  command diagnostics. Keep normal output and recovery receipts separate.
  Remove the flag to turn it off.

## Read the trace

A generated trace ID groups events. Span and parent IDs pair nested calls.
`started_ns` uses a monotonic clock in the reporting process. Durations and
exclusive time use milliseconds. Statement counts include nested calls.
Rows are present when the driver supplies a count. Unknown counts are null.
Outcomes distinguish success and error without query text, parameters,
record values, credentials or exception messages.

| Phase | What the duration includes |
| --- | --- |
| `session.reserve`, `session.construct`, `session.begin` | Pool allocation lock and reservation, ORM construction and transaction start |
| `session.checkout` | Connection acquisition including pool wait, connection establishment and pre-ping |
| `session.pool_wait`, `session.pre_ping` | Blocking pool queue acquisition and SQLAlchemy’s connection ping, timed separately when attempted |
| `session.context`, `sql.execute` | Transaction-local identity and settings, driver execution including transport |
| `object.resolve`, `object.serialize` | Selection and conversion to a plain object |
| `object.query`, `object.materialize` | ORM statement execution followed by fetching and hydrating results. The driver may buffer rows during execution. |
| `search.candidate`, `search.load`, `search.format` | Search phases including database execution, result materialization and presentation |
| `graph.encode`, `graph.hash` | Serialization and digest time within `graph.revision` |
| `graph.page`, `graph.hydrate`, `graph.revision` | Bounded traversal, object hydration and graph revision serialization plus hashing |
| `factory.flush_instances`, `factory.flush_links` | ORM flush including database allocation and audit triggers |
| `session.commit`, `session.rollback`, `session.close` | Transaction completion and session cleanup |
| `migration.transfer`, `migration.encode`, `migration.wait_for_encoding` | Summed cursor iteration, inline evidence preparation and processing, or wait for ordered worker output |
| `migration.acquire_fence`, `migration.release_fence` | Native acquisition and release operations, distinct from total time with the gate closed |

For batch creation, compare the `statements` and `batch_size` fields of each
flush event. A flush can execute multiple statements. Counts refer to SQL
sent by the driver. Allocation and audit work inside triggers contribute to
duration without adding driver statements. The benchmark population windows
record these counts as `instance_flush_statements` and `link_flush_statements`.

`trace.report()` groups call counts, statement counts, duration and nearest-rank
p50, p95 and p99 by phase. Inspect `trace.events` to pair a slow parent
with its children. Nested times overlap. Use exclusive time for the remainder,
and keep parallel workers separate. Batch transfer and processing are accumulated
over the same batch interval. The benchmark kit reports its own response
serialization as `serialization_ms`.

Use sampled diagnostics to investigate a slow path. For headline measurements,
disable tracing and compare the same data, hardware, pool, selector, client
count and revision. Record tracing overhead separately. The [benchmark
kit](../tools/db_loadtest/README.md) is opt-in.
