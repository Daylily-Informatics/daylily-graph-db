# TapDB performance and capacity

[Read the benchmark report (PDF)](../tools/db_loadtest/results/TapDB-benchmarks-2026-12.pdf) · [Browse the data](../tools/db_loadtest/results/README.md) · [Run the kit](../tools/db_loadtest/README.md)

**Start with the operation the user is waiting for.** At one million synthetic objects
on Aurora PostgreSQL 18.6.2, TapDB 18.0.0 returned a typed record in 67 ms at p95.
A rare free-text query took **23.51 seconds** at p95 on the same fixture. Adding
connections would allow more searches to compete for the same database work.

## How growth affected response time

![TapDB 18.0.0 throughput and p95 by workload at 10,000, 100,000 and 1,000,000 objects](../tools/db_loadtest/results/virginia-2026-12/growth.png)

In each cell below, the first number is **complete operations per second** and
the second is **p95 response time in milliseconds**. Higher throughput and
lower latency are desirable. At p95, 95% of the measured complete requests
finished within that time.

| Synthetic objects | Typed lookup | Exact search | Depth-32 graph | Rare free text |
| ---: | ---: | ---: | ---: | ---: |
| 10,000 | 522.97 / 57.43 | 402.43 / 71.89 | 4.42 / 4,606 | 67.87 / 290 |
| 100,000 | 444.31 / 67.64 | 357.86 / 85.27 | 4.69 / 4,342 | 6.72 / 2,618 |
| 1,000,000 | 468.08 / 67.29 | 350.51 / 85.31 | 4.52 / 4,638 | 0.69 / 23,509 |

The [growth study](../tools/db_loadtest/results/virginia-2026-12/README.md)
used a single `db.r8g.large` writer and a `t3.2xlarge` driver in the same
Virginia zone, with 16 clients and 16 pool slots. Each operation ran in its
own five-minute window. The clients waited for each call to return before
submitting another. This measures library calls under fixed concurrency.
An application with an independent arrival rate can also accumulate a queue.

At one million objects, graph throughput rose **101.6%** over 16.0.1.dev4.
Typed throughput rose **1.8%** and its p95 increased **5.9%**. The 2×
typed-read target remains unproven. A tenfold increase in objects cost
roughly a tenfold loss in rare-search throughput at each step. The first
measured p95 above one second occurred at 100,000. There were no samples
between 10,000 and 100,000. The study leaves the exact threshold and
maximum supported database size open.

## Choose a read path

| What you know | Start with | What to measure |
| --- | --- | --- |
| Caller has an exact identifier and record type | Typed lookup, or a [grouped read](tapdb-18-release-notes.md#read-the-right-data) for several selectors in one transaction | Total latency, checkout and transaction time |
| Caller needs a particular property | [A typed JSONB predicate](combined-search.md) with the correct value type and scope | Rows inspected per result under the runtime role |
| Caller only knows a substring | [Free-text strategy](search-and-graph.md#text-strategy-selection) with explicit pagination | Rare hits, common hits, misses, subsequent pages and write cost |
| Caller is tracing provenance | [Bounded traversal](search-and-graph.md) with an explicit relationship filter | Degree, depth, limits reached, returned nodes and edges, completeness |
| Caller wants recent activity | [An explicit query window](query-windows.md) | Time range, ordering, cursor stability and boundary behavior |

An exact selector and substring search answer different questions. Preserve
the caller's intended results, scope and pagination when tuning. A JSONB
filter can narrow a typed query. Durable relationships belong in lineage.
Use a [typed external reference](external-references-and-federation.md)
for an object owned by another service.

### Before adding an index

The [separate index experiment](../tools/db_loadtest/results/index-2026-12/README.md)
used an equivalent second rig. At 100,000 objects the default rare query
still scanned the table with a valid trigram index. Throughput differed by
0.6%, while incremental loading ran 10.8% slower. A JSONB expression index
increased total instance-index storage from 35.18 to 260.92 MiB. The sampled
equality query used the primary key in both cases.

Keep both indexes opt-in. First compare the plans selected for the actual
predicate, data distribution, role and tenant. Include load time and storage
alongside query latency. A one-client diagnostic favored `guarded` for this
rare literal, but it still inspected the full candidate set. Its performance
under concurrent load remains an open question.

### Graph cost depends on the neighborhood

The growth run queried the same eight-child root with a depth limit of 32.
It measured the effect of a growing database around that root. A wide or
densely connected component can reach traversal limits on a much smaller
database. Report partial results separately from complete graphs. A fast
truncated response cannot demonstrate faster complete traversal.

The [read-only browser](graph-browser.md) displays an authorized, already
loaded snapshot. The benchmark measures the graph request. It excludes
browser layout, drawing, user interaction, remote federation and HTTP time.

## Budget connections per application process

An example service with separate record, graph and session pools could
start with **10 connections per application process**. This is a sizing
example. None of the benchmark runs established an optimal shared-service setting.

| Pool | Example setting | Maximum connections |
| --- | --- | ---: |
| Typed reads and application transactions | `target.execution.processes=1`, `workers=4`, `total_pool_size=4` and constructor `max_overflow=0` | 4 |
| Separately constructed graph or admin pool | `admin.db_pool_size=4`, `admin.db_max_overflow=0` | 4 |
| Host session store, if separate | Minimum 1, maximum 2 | 2 |

Count each distinct pool once. Two app processes with all three pools allow
20 connections. Multiply by the actual replica count, then include job workers,
observers, migrations and other services that use the same writer. Leave room
for database operations. A pool ceiling is different from the number of
connections currently checked out.

Pass [runtime options](runtime-and-cli.md#runtime-read-settings) through
the connection constructor. An independent `read_object` call may use a
worker. A grouped `read_objects` request shares one transaction. Ordinary
sessions use the caller's share of the pool. Changing reader worker counts
does not parallelize a database transaction. The loader's
`--population-workers` is a separate benchmark setting.

On the [smaller 16.0.0 host](../tools/db_loadtest/results/earlier-2026-12/README.md#concurrency-and-queueing),
four clients completed 601 reads/s with 9 ms p95. At 64 clients the same
pool delivered 594 reads/s with 587 ms p95. Increase concurrency when queue,
checkout, SQL and server measurements support it. The Virginia studies
did not compare writer classes, new reader replicas, memory settings or disks.

## Measure a change

1. Use [scoped timing](debug-timing.md) to identify the slow operation.
   Compare complete latency, queueing, checkout, SQL and close separately.
   Their percentiles overlap and cannot be added.
2. Select a [matched version trial](../tools/db_loadtest/MATCHED.md),
   [object-count sweep](../tools/db_loadtest/STUDY.md) or
   [query diagnostic](../tools/db_loadtest/READS.md). Use an isolated
   database and synthetic data. Population, writes and recovery persist changes.
3. Record the client tag or commit, schema and kit revisions, hardware,
   pool, active clients, workload, selector, timing and outcome counts.
   Use the same settings for both arms when attributing a change.
4. [Publish public aggregates](../tools/db_loadtest/PUBLISHING.md).
   A rank badge compares eligible submissions within its declared group.
   A matched upgrade comparison answers a separate question.

For downtime estimates, start with [migration and recovery measurements](../tools/db_loadtest/results/earlier-2026-12/README.md#migration-and-recovery).
A compatible upgrade can skip apply. A small fixture's apply duration cannot
predict the time to back up and restore a production database.
