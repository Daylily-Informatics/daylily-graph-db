# Capacity, release, migration and recovery experiments

[All studies](../README.md) · [PDF report](../TapDB-benchmarks-2026-12.pdf) · [Virginia growth](../virginia-2026-12/README.md)

**The smaller Aurora runner reached a throughput plateau at four to eight
clients.** The local machine behaved differently. Keep the two environments
separate when sizing a service.

| Series | Environment | What changes |
| --- | --- | --- |
| Local capacity and query investigations | Shared Darwin arm64 host, 10 logical CPUs, 32 GiB, community PostgreSQL 16.13 | Source revision, operation, data size, arrival pattern and pool |
| Local migration comparisons | Apple M5, 10 cores, 32 GiB, PostgreSQL 16.13 or 18.6 | Fetch sizes and CPU workers on synthetic copies |
| Virginia release trials | AWS us-east-1a, `t3.medium` runner, single `db.t4g.medium` Aurora PostgreSQL 18.6.2 writer | Clients, pool, version, read path, write strategy or migration class |
| [Larger Virginia growth and index rigs](../README.md) | AWS us-east-1a, `t3.2xlarge` and `db.r8g.large` | Object count or optional indexes |

## Concurrency and queueing

The [16.0.0 sweep](aurora-16.csv) includes 1k-object calibration and
10k-object fixed-client, independent-arrival, pool, read and write trials.
The first experiment below fixed the pool at eight slots. The second
fixed concurrency at 16 clients. Both used 10k objects, 60 s warm-up
and 300 s measured per point. No overflow was available.

| Clients | Pool slots | Typed reads/s | p95 (ms) |
| ---: | ---: | ---: | ---: |
| 1 | 8 | 223.99 | 5.17 |
| 2 | 8 | 425.32 | 5.82 |
| 4 | 8 | 601.40 | 8.97 |
| 8 | 8 | 615.17 | 19.20 |
| 16 | 8 | 607.39 | 97.05 |
| 32 | 8 | 598.21 | 274.10 |
| 64 | 8 | 594.11 | 587.18 |

| Clients | Pool slots | Typed reads/s | p95 (ms) |
| ---: | ---: | ---: | ---: |
| 16 | 4 | 579.84 | 148.59 |
| 16 | 8 | 608.24 | 99.79 |
| 16 | 16 | 632.92 | 39.77 |

The two 16-client, eight-slot rows came from different windows. With
independently scheduled arrivals, 522.90 offers/s raised p95 to 204 ms.
At 615.17 offers/s, p95 reached 12.85 s and 7,921 calls were unfinished.
At 707.45 offers/s, 46,458 were unfinished. Returning to 61.52 offers/s
left one unfinished by the end of recovery. Completions in a recovery
window can exceed new arrivals because earlier work drains there.

[Minute windows](aurora-16-minutes.csv) · [Half windows](aurora-16-halves.csv) · [Cloud observations](aurora-16-cloud.csv)

## Version comparisons

**Long paired reads.** Three pairs on the small host compared release
16.0.0 with the development revision 16.0.1.dev4. They used 10,000 objects,
one driver, 16 clients and 16 regular slots, with 60 s warm-up and 300 s
measured. The median of the three candidate/control ratios was 1.252×.
None reached the absolute target of 379,754 complete reads in 300 s.
Both hosts used burst credits. No disk block reads were recorded in these
six warm windows. Keep run order and cache state in view.

| Pair | 16.0.0 reads/s | 16.0.1.dev4 reads/s | Control p95 (ms) | Candidate p95 (ms) |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 636.25 | 768.43 | 39.57 | 32.68 |
| 2 | 616.93 | 773.71 | 40.74 | 32.28 |
| 3 | 609.43 | 762.75 | 41.41 | 32.60 |

[Run IDs and commits](aurora-paired.csv) · [Cloud observations](aurora-paired-cloud.csv) · [Matched protocol](../../MATCHED.md)

**Short release trials.** The [16.0.0 to 17.0.0 comparison](aurora-17.csv)
used 10k objects on a 17.0.0 schema with 16 clients, 16 slots, 5 s warm-up
and 20 s measured. Each cell is the median of three windows. The median of
window p95s differs from a percentile pooled across every request.

| Workload | 16.0.0 ops/s | 17.0.0 ops/s | Change | 16.0.0 p95 (ms) | 17.0.0 p95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Typed | 612.05 | 755.80 | +23.5% | 40.34 | 33.53 |
| Exact | 471.00 | 589.45 | +25.1% | 54.14 | 42.56 |
| Rare text | 56.05 | 27.50 | −50.9% | 354.52 | 732.17 |
| Depth-32 graph | 2.70 | 5.85 | +116.7% | 6,496.86 | 3,700.13 |

Depth-one traversals produced 2,489 partial responses on 16 and 4,069
on 17 across the three trials. Neither returned a complete graph at that
bound. The depth-32 retry is a separate workload. These short windows
do not establish sustained capacity.

## Writes and delivery

- [16.0.0 mutation probes](aurora-16.csv) recorded 36.56 new claims/s and
  107.26 replays/s. Both the branch count and the target distribution
  mattered. See `W-5` through `W-8` for creates, links and contention.
- [16.0.0 outbox](aurora-16-operations.csv) used ten messages at fan-out
  one, two and eight, with one or four workers. For 80 destinations,
  dispatch completed 59.20 destinations/s with one worker and 144.42
  with four. This small batch measured synthetic callbacks.
- [Individual and bulk creation](aurora-17-operations.csv) used one
  worker and a 10,000-object recovery shape with 20,000 links. Individual
  creation took 220.89 s on 16 and 222.23 s on 17. Batch creation took
  173.43 s on 17, or 57.66 objects/s versus 45.00 individually. The
  separate `readfixture` row used a different shape.

## Migration and recovery

**Local inventory work.** Each synthetic copy had 10,278 ordinary rows and
30,721 audit revisions. All rows below are elapsed seconds for the apply
phase. The fence column measures the time writers were excluded.
The larger fetch sizes alone changed little. With eight CPU workers, apply
took 28.0% less time on the 15.x fixture and 35.7% less on 16.x.

| Workers | Ordinary / audit rows per fetch | 15.0.2.1 on PG 16.13 apply / fence (s) | 16.0.1.dev4 on PG 18.6 apply / fence (s) |
| ---: | ---: | ---: | ---: |
| 1 | 256 / 64 | 10.65 / 9.38 | 10.60 / 9.29 |
| 1 | 4,096 / 1,024 | 10.75 / 9.52 | 10.54 / 9.26 |
| 4 | 4,096 / 1,024 | 8.15 / 6.79 | 7.51 / 6.26 |
| 8 | 4,096 / 1,024 | 7.66 / 6.41 | 6.82 / 5.58 |

[Dry-run and apply timings](local-migrations.csv) include inventory,
comparison, hashing, receipt and allocator intervals. The version column
records installed metadata for the experimental branch. These are single
runs on local copies. They cannot establish released defaults or predict
downtime at millions of rows.

**Aurora installation and upgrade.** [Command outcomes](aurora-migrations.csv)
record separate fresh, upgrade and nullable-column fixtures. The fresh
version command exited 1. Subsequent schema, seed, binding and application
steps each exited 0. The 16 to 17 compatibility check took 1.59 s and the
17 runtime step 1.60 s. A full apply took 7.79 s. An attempt to use the
nullable path after that apply exited 2 because allocator changes required
the full path. The successful nullable change on a separate eligible copy
took 5.59 s, followed by a successful runtime check. Each value covers one
command. Setup, recovery point preparation and service downtime are separate.
Use [typed migration eligibility](../../../../docs/typed-migrations.md)
to choose a procedure.

**Evidence size.** In the [local recovery series](local-operations.csv),
one 15.x development fixture restored 7,904 business objects and 15,808
links. The 7,920-object capture exceeded its 128 MiB evidence budget. Audit
history and payload size matter. This boundary applies only to that fixture.
Retain nonzero exit codes and distinguish plan, create and restore outcomes.
In a [separate before/after trial](local-recovery.csv) on 35,240 counted
rows, create wall time fell from 12.24 s to 6.02 s and restore from 11.65 s
to 7.73 s. Both captures produced 124,650,912 bytes of inventory evidence.

## Local capacity and query trials

The original local series spans a 14.2.9 baseline and several development
revisions leading to 15. [Settings by run](local-settings.csv) identify
the source, schema, driver, pool and recorded environment. The functions
and populations differed between drivers. Treat each row as historical.

| Experiment | Observation |
| --- | --- |
| [Fixed clients and arrival sweeps](local-stages.csv) | At 10k objects with pool eight, 16 clients peaked at 1,861.73 typed reads/s. Two five-minute windows at 2,140.99 offers/s ended with 68,947 and two pending. Offset and host contention differed. |
| [45-minute hold](local-minutes.csv) | At 2,140.99 offers/s, 985,160 were unfinished at the end. The backlog rose from one at minute 34 to 44,062 at minute 35. Other work overlapped. |
| [Portable pool comparison](local-stages.csv) | With 16 clients, pools of four, eight and 16 delivered 814.68, 850.32 and 877.59 reads/s. A separate suite shared the machine. |
| [Query variants](local-search.csv) | Ordered local trials at 10k and 1M retained rejected and revised filters. The final scoped 1M rare search reduced median elapsed time by 23.85% while the common query increased by 63.65%. Search samples used three requests and a limit of 50. |
| [Transaction pressure](local-pressure.csv) | With 64 clients, pool eight and 10k objects, median statements fell from three to two. Throughput rose from 2,824.89 to 2,977.61 reads/s. Checkout p95 remained above 137 ms. |
| [Recovery, dispatch and lease diagnostics](local-operations.csv) | Includes early errors, partial runs, native inventory limits and successful isolated restores. |

### Reading the files

- `useful_s` or `goodput` counts complete successes per second.
  `total_p95` uses milliseconds. The historical point driver could include
  partial successes in latency. Read `latency_population` before comparing.
- `total`, `checkout`, `sql` and related arrays in the pressure trial are
  p50, p95 and p99 in milliseconds. Statement arrays are counts. Peak RSS
  from the Darwin driver is in bytes. `tier` is the object count.
- Join window rows on the recorded `run`, `stage` and `phase` where present.
  Match paired cloud windows by label and UTC overlap. Blanks are unrecorded
  or inapplicable. A completed operation and successful recovery are
  different outcomes.
