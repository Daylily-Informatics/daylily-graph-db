# Do optional indexes help this workload?

[All studies](../README.md) · [PDF](../TapDB-benchmarks-2026-12.pdf) · [Run settings](environment.csv) · [Native aggregates](aggregates.json)

**The two tested indexes do not justify a default change.** In the 100,000-object
trial, the standard rare-text search still scanned the table after a trigram
index was available. The JSONB equality query continued to use the primary
key. Both indexed databases loaded new objects more slowly than the control.

## Experimental design

A separate Virginia rig ran TapDB 18.0.0 using the 2.2.0 kit. Client, schema and
kit all reported revision `664bd1f6d566707c3d7bdf0a986cdfd609b18ffb`. A
`t3.2xlarge` runner and single `db.r8g.large` Aurora PostgreSQL 18.6.2 writer
shared us-east-1a. See the [environment for every call](environment.csv).
The [growth series](../virginia-2026-12/README.md) ran on different machines.

Three separate synthetic databases on this writer received the same tiered
fixture. The control retained the standard schema. One database added the
optional instance trigram GIN index. The other added an experimental B-tree on
`(json_addl['properties']['payload'], uid)` for rows where `is_deleted IS FALSE`.
The latter expression indexes a JSONB value. It does not index every JSON path.

The initial load preceded index creation. At 10k the order was control, trigram,
JSONB. At 100k the order was trigram, JSONB, control. There was no cache reset.
Timing includes a single run per load or concurrent condition. This report
covers the two sizes with complete comparison sets at the cutoff.

## Write cost and storage

| Database | Initial 10k objects/s | Next 90k objects/s | Change vs control for next 90k | Storage at 100k |
| --- | ---: | ---: | ---: | --- |
| Control | 69.71 | 183.57 | Reference | 35.18 MiB, all instance indexes |
| Trigram | 73.26 | 163.67 | −10.8% | 17.24 MiB, trigram index alone |
| JSONB | 68.12 | 172.78 | −5.9% | 260.92 MiB, all instance indexes |

The [setup commands](setup.csv) took 0.448 s for the extension, 2.042 s
for the trigram index and 0.640 s for the JSONB index at 10k. These are
operator command times on a small existing dataset. [Load intervals](population.csv)
exclude separate index creation. The loader requested eight workers and a
pool of eight. Only the second interval measures writes with indexes in place.

## Rare search under load

Each [closed-loop window](closed.csv) used 16 clients and 16 slots, no
overflow, offset 765, PostgreSQL telemetry, 60 s warm-up and 300 s measured.
The two text windows at each size used the default `candidate` strategy.

| Objects | Control ops/s | Trigram ops/s | Control p95 (ms) | Trigram p95 (ms) |
| ---: | ---: | ---: | ---: | ---: |
| 10,000 | 66.15 | 65.07 | 309.49 | 308.46 |
| 100,000 | 6.76 | 6.80 | 2,580.14 | 2,564.40 |

At 100k the observed difference was +0.6% throughput. Both sampled plans
returned one row after a sequential scan removed 100,003 rows. The trigram
index was valid. This comparison does not isolate why PostgreSQL chose that
plan. Preserve row-level security and use the actual runtime role when
investigating. There is no concurrent guarded or JSONB result in this series.

## Single-client diagnostics

[Diagnostic results](diagnostics.csv) include 232 rows of timing and storage
observations. Text and predicate cases used nine rotated samples with one
pool slot. The table gives the median elapsed time for rare matches.
The [plan extract](plan-nodes.csv) records nodes in traversal order, index
names, rows, loops and rows removed by filters. It excludes SQL, values and
private bindings. The samples are separate from the timed loops.

| Operation | Database | 10k median (ms) | 100k median (ms) |
| --- | --- | ---: | ---: |
| Candidate page 1 | Control | 29.576 | 275.785 |
| Guarded page 1 | Control | 16.526 | 153.361 |
| Fields page 1 | Control | 29.319 | 294.440 |
| Candidate page 1 | Trigram | 29.228 | 274.820 |
| JSONB rare equality | Control | 8.089 | 87.179 |
| JSONB rare equality | JSONB | 8.028 | 85.279 |
| JSONB rare text | Control | 95.682 | 939.459 |
| JSONB rare text | JSONB | 95.775 | 940.994 |

Guarded search cut median latency by 44.4% on the 100k control. It walked
the primary key and still removed 100,003 rows. Its benefit on one literal
leaves the growth problem unresolved. The JSONB equality plans removed
100,002 rows. The JSONB text plans used sequential scans. Use the
[full matrix](diagnostics.csv) for common terms, misses, later pages,
short strings, wildcard and escape behavior, Unicode and combined predicates.

## Graph diagnostics

The control rotated four strategies eight times each. For a complete
16-node, 32-edge component at 100k, the medians were as follows.

| Endpoint loading | Reverse edges | Total (ms) | SQL statements (count) |
| --- | --- | ---: | ---: |
| Joined | Reread | 43.974 | 8 |
| Joined | Reuse | 41.101 | 8 |
| Select-in | Reread | 66.882 | 18 |
| Select-in | Reuse | 62.333 | 16 |

Use edge reuse only within a consistent snapshot. For the 128- and
8,192-degree fixtures, every variant returned partial results at the
configured bounds. A single response can report multiple limits.
The separate 16-client `W-3/8/32` control completed 4.89 graphs/s at 10k
and 4.67 at 100k. Its root and concurrency differ from the component timings.

## Reproduce the measurement

Prepare each database independently using [setup](../../SETUP.md).
Apply optional indexes only on isolated copies under operator authority.
Use [the documented text, predicate and graph diagnostics](../../READS.md)
at the same size. The study used `read-text --repeat 9` on control and
trigram, `read-predicates --repeat 9` on control and JSONB, and
`read-graph-plans --repeat 8` on control. Supply `--size` for each call.
Run `closed` separately for `W-2/rare` on control and trigram and
`W-3/8/32` on control. Keep the reported pool, clients, offset and timing.
Changing the selector, driver or index definition creates a new condition.
