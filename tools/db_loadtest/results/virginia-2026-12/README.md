# Scaling typed reads, search and graph traversal on Aurora

[Performance guide](../../../../docs/performance.md) · [All studies](../README.md) · [Report (PDF)](../TapDB-benchmarks-2026-12.pdf) · [Paired measurements](comparison.csv) · [Run settings](environment.csv)

**At 1 million objects, TapDB 18.0.0 completed 4.52 graph traversals/s and
468 typed reads/s.** Relative to the 16.0.1.dev4 development build, that is
a 101.6% gain for graphs and 1.8% for typed reads. Rare text lost 43.6%
of its throughput. Its p95 increased from 13.32 s to 23.51 s.

The snapshot includes the three matched checkpoints completed by
15 December 2026 at 08:20 UTC. Each client completed 12 read windows.
The two runs recorded 692,408 and 790,519 complete reads respectively.
No read window recorded a partial result or an unexpected error. Each had
16 requests in flight at the cutoff. Rates exclude those unfinished calls.

![Throughput and p95 response time for four workloads across three object counts](growth.png)

## Matched checkpoints

Rates count complete operations per second. The two change columns use
100 × (18.0.0 / 16.0.1.dev4 − 1). For latency a decrease means faster
responses. Each cell represents one 300-second window. There were no
independent repeats at these exact settings.

| Objects | Operation | 16 dev ops/s | 18 ops/s | Rate change | 16 dev p95 (ms) | 18 p95 (ms) | p95 change |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 10,000 | Typed lookup | 645.55 | 522.97 | -19.0% | 43.87 | 57.43 | +30.9% |
| 10,000 | Exact search | 327.77 | 402.43 | +22.8% | 98.61 | 71.89 | -27.1% |
| 10,000 | Depth-32 graph | 2.02 | 4.42 | +118.5% | 10,340.25 | 4,606.40 | -55.5% |
| 10,000 | Rare text | 117.41 | 67.87 | -42.2% | 206.66 | 290.08 | +40.4% |
| 100,000 | Typed lookup | 235.55 | 444.31 | +88.6% | 109.03 | 67.64 | -38.0% |
| 100,000 | Exact search | 211.49 | 357.86 | +69.2% | 133.26 | 85.27 | -36.0% |
| 100,000 | Depth-32 graph | 2.07 | 4.69 | +126.4% | 9,617.90 | 4,341.99 | -54.9% |
| 100,000 | Rare text | 12.16 | 6.72 | -44.8% | 1,492.94 | 2,618.05 | +75.4% |
| 1,000,000 | Typed lookup | 459.58 | 468.08 | +1.8% | 63.52 | 67.29 | +5.9% |
| 1,000,000 | Exact search | 290.93 | 350.51 | +20.5% | 100.04 | 85.31 | -14.7% |
| 1,000,000 | Depth-32 graph | 2.24 | 4.52 | +101.6% | 8,728.90 | 4,637.81 | -46.9% |
| 1,000,000 | Rare text | 1.23 | 0.69 | -43.6% | 13,321.08 | 23,508.63 | +76.5% |

### Where size mattered

- **Rare text** first exceeded 1 s p95 at the 100k checkpoint in both series.
  On 18.0.0 the [stage counters](stage-counters.csv) recorded 24,057,
  2,404 and 258 sequential scans of `generic_instance` at 10k, 100k and 1M.
  At 1M the scans read 258,001,032 tuples. These stage counters include warm-up.
  The timed interval alone completed 208 searches. Dividing one by the other
  would mix time windows. The [separate index study](../index-2026-12/README.md)
  compared plans, storage and loading cost.
- **Typed and exact reads** on 18.0.0 stayed below 86 ms p95 at each size.
  The earlier build dipped at 100k and recovered at 1M. The 88.6% typed
  gain at 100k did not persist at 1M. A single window cannot identify why.
- **Depth-32 traversal** more than doubled throughput in each pair. The
  original eight-child root stayed fixed. These calls consistently took
  seconds at p95. The surrounding database grew while the selected
  neighborhood kept the same relationships.

## Loading objects and lineage

The loader created two links per object on average plus native audit history.
Each rate uses only new objects divided by the elapsed population command
time for that interval. It includes command overhead. The first tier builds
the initial hubs. Additional workers act on independent components above 10k.

| Start → finish | Added objects | Total links | 16 dev objects/s | 18 objects/s | Rate change |
| --- | ---: | ---: | ---: | ---: | ---: |
| 0 → 10,000 | 10,000 | 20,000 | 66.32 | 78.85 | +18.9% |
| 10,000 → 100,000 | 90,000 | 200,000 | 114.08 | 185.49 | +62.6% |
| 100,000 → 1,000,000 | 900,000 | 2,000,000 | 154.78 | 181.25 | +17.1% |

The earlier run stopped by request during the next interval. The last
logged milestone was **6,960,000 committed objects and 13,920,000 links**.
This is a lower bound. The 18.0.0 run had begun its next load at the
cutoff. Neither series has a completed 10M or 100M read checkpoint in this
snapshot. The maximum supported size remains unknown.

## How to reproduce the comparison

| Condition | Setting |
| --- | --- |
| Reference | TapDB 16.0.1.dev4, untagged client and schema revision `a782ee41ca1d370d63498fc88e0c3833d41744f2`, started December 14 at 13:47 UTC |
| Repeat | [TapDB 18.0.0](https://github.com/Daylily-Informatics/daylily-tapdb/releases/tag/18.0.0), client and schema revision `664bd1f6d566707c3d7bdf0a986cdfd609b18ffb`, started December 15 at 05:32 UTC |
| Driver | Benchmark kit 2.1.0, revision `ffd5cb32ed26cdb11c96cc6f8ce3aad2482a7714` for both runs |
| Runner | AWS us-east-1a, t3.2xlarge, 8 logical CPUs, 31,718 MiB visible RAM, unlimited credits, gp3 4,608 GiB at 6,000 IOPS and 250 MiB/s |
| Database | Same zone, Aurora PostgreSQL 18.6.2 (PostgreSQL 18.6), Standard storage, one db.r8g.large writer, no readers |
| Database settings | 4 MB work_mem, 1,301,015 shared buffer blocks, JIT off, synchronous commit on, zero parallel workers per gather |
| Client stack | Python 3.12.3, SQLAlchemy 2.0.59, psycopg2-binary 2.9.13, meridian-euid 2.1.0, issuance profile 1 |
| Population | Separate fresh synthetic databases, same tiered template pack, eight requested writers, ordinary native creation, pool 8 |
| Reads | One process, 16 clients, pool 16, overflow 0, one PostgreSQL observer, selector offset 765, closed loop, 60 s warmup then 300 s per measurement |

Prepare independent databases and state directories using the
[dedicated target procedure](../../SETUP.md). Install the exact measured
client for each arm and use the original kit for the historical comparison.
The [growth driver](../../STUDY.md) runs `W-1/typed`, `W-2/exact`,
`W-3/8/32` and `W-2/rare` in order. Population commits permanent changes.
New kit revisions can use a different selector. The original driver switched
from in-memory selection to mapped JSONL at 100,000. Both arms used the same
selector at each size. Record a new series when changing drivers.

The runs shared hardware at different times. The first database remained
stored during the second run. Cache state and background activity varied.
Runner credits at the first tier ranged from 36.83 to 86.00 for the reference
and 2,222.37 to 2,259.52 for the repeat. There was no change to requested
workers, indexes or memory between runs. This is a whole-version comparison.

## Evidence and reuse

| Public evidence | 16.0.1.dev4 | 18.0.0 |
| --- | --- | --- |
| Kit aggregate records, 15 per client | [Reference JSON](16.0.1.dev4/aggregates.json) | [Repeat JSON](18.0.0/aggregates.json) |
| Incremental population | [Reference](16.0.1.dev4/population.csv) | [Repeat](18.0.0/population.csv) |
| Cloud observations, UTC | [Reference](16.0.1.dev4/telemetry.csv) | [First checkpoint only](18.0.0/telemetry.csv) |
| Samples, units and actual coverage | [Reference metadata](16.0.1.dev4/metrics.csv) | [Repeat metadata](18.0.0/metrics.csv) |

Join `baseline_run` and `repeat_run` in [comparison.csv](comparison.csv) to
`run` in the JSON, [read windows](reads.csv), [environment](environment.csv),
[PostgreSQL stage counters](stage-counters.csv) and [writer windows](windows.csv).
Render each client separately with the [offline report](../../PUBLISHING.md).
Use [matched trials](../../MATCHED.md) before attributing a measured change to one cause.

Writer averages use whole one-minute buckets inside the measured interval.
Each metric reports its own sample count. At 10k, the repeat has three full
writer CPU samples for rare text. Its runner CPU samples arrived every five
minutes. CloudWatch access was unavailable for later repeat windows. A zero
sample count means no observation. Empty means are unavailable, never zero CPU.
PostgreSQL counters and client results cover all three checkpoints.

### Earlier reports

These snapshots preserve the data available when they were written.
For results through 1M use the [combined report](../TapDB-benchmarks-2026-12.pdf).

- [16.0.1.dev4 growth and interruption (PDF)](TapDB-16.0.1.dev4-Aurora-growth.pdf)
- [18.0.0 first 10k comparison (PDF)](TapDB-18.0.0-vs-16.0.1.dev4-10000-objects.pdf)
- [10k throughput and latency changes (SVG)](read-changes.svg)
