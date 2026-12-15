# TapDB benchmark kit

**Read existing results** · [Archive](results/README.md) · [PDF report](results/TapDB-benchmarks-2026-12.pdf) · [Performance guide](../../docs/performance.md)

For growth, compare [three completed sizes](results/virginia-2026-12/README.md).
For index choices, use the [separate control and index trials](results/index-2026-12/README.md).
For [concurrency, migration and recovery](results/earlier-2026-12/README.md),
keep the original fixture sizes and machine classes alongside the rates.

**Find the point where extra demand starts building a queue.** Run real TapDB transactions against your dedicated PostgreSQL target, separate database time from time spent waiting for a worker or connection, and share the measurements without sending the database.

[Prepare a target](SETUP.md) · [Read diagnostics](READS.md) · [Write diagnostics](WRITES.md) · [Outbox and recovery](OPERATIONS.md) · [Reproduce the study](STUDY.md) · [Share results](PUBLISHING.md)

```mermaid
flowchart LR
  C["Your private v4 configuration"] --> R["Runtime principal<br/>tenant and actor"]
  S["Seed pack and typed data"] --> DB[("Dedicated PostgreSQL")]
  R --> DB
  A["Clients or independent clock"] --> R
  R --> E["Private operation events"]
  E --> M["Window statistics"]
  M --> G["Public JSON"]
  G --> H["Offline plots, configurations and CSV"]
  G --> I["Matched leaderboard and rank badges"]
  DB --> B["Native full backup"]
  B --> D[("Separate rehearsal database")]
```

Use an isolated, non-production database with its own runtime and operator roles. Population, write tests, mixed runs, outbox and some diagnostics **commit real changes**. A restore creates a separate database. The kit never cleans up your database. There is no bundled database, registry grant, network discovery or unscoped administrator session.

Use [opt-in bulk population and phase timing](SETUP.md#compare-growth-writers). Ordinary population remains the default. Compare both paths on separate, equivalent starting datasets.

## Start with one read

This is an opt-in workload, outside the test suite and CI. The supplied commands run only when you invoke them. Run this version against PostgreSQL 18.6. Keep the original 16.13 local series separate. Managed database results belong in a separate series.

1. From the checkout, enter `tools/db_loadtest`. Use Python 3.12 and the pinned TapDB 18.0.0 benchmark client. This pin preserves the measured environment independently of the package in the installation guide. Record the exact database backend, server patch and schema revision separately from the client version. Platform and transitive dependencies may vary.

   ```sh
   python3.12 -m venv .venv
   . .venv/bin/activate
   python -m pip install -r requirements.txt
   export REVISION=18.0.0
   ```

2. Set `ENVIRONMENT` to the absolute path of the [public deployment descriptor](SETUP.md#deployment-descriptor). Set `TARGET_CONFIG`, `PRIVATE_STATE`, `RESULTS`, `PACK_DIR` and `INSTANCE_PREFIX` for your installation. Follow [setup](SETUP.md) to provision and seed a dedicated target and populate **1,000** objects. Use only the assigned prefix for the benchmark templates. Start Python in the kit directory for each command.

3. Set `REVISION` and `SCHEMA_REVISION` to the actual installed client and provisioned schema revisions. For ranked results, supply the matching [release record and kit revision](PUBLISHING.md#ranking-rules). The included 16.0.0 receipt belongs only to that control arm. For an untagged development build record its exact source commit. Define the following shell function. Each call names the public experiment and pool size. Global options go before the subcommand.

   ```sh
   run_tapdb_benchmark() {
     local experiment="$1" connections="$2"
     shift 2
     python -m tapdb_benchmark \
       --config "$TARGET_CONFIG" --environment "$ENVIRONMENT" --state "$PRIVATE_STATE" --out "$RESULTS" \
       --label "$experiment" --revision "$REVISION" --schema-revision "$SCHEMA_REVISION" \
       --pool "$connections" "$@"
   }

   run_tapdb_benchmark first-read 8 probe --size 1000 \
     --work W-1/scope W-1/typed W-2/exact --repeat 3 --telemetry client
   ```

4. To profile concurrency on the same target, keep the pool fixed and change the number of waiting clients. This deliberately short example is useful for orientation. Use [the study schedule](STUDY.md) to measure sustained behavior.

   ```sh
   run_tapdb_benchmark first-sweep 8 closed --size 1000 --work W-1/typed \
     --clients 1 4 8 16 --warm 5 --seconds 20 --telemetry client
   ```

5. Set `REPORT_DIR` to a new output directory. Use a directory of only kit aggregate JSON files as input. [Publishing](PUBLISHING.md) explains which files to distribute.

   ```sh
   python -m tapdb_benchmark report --inputs "$RESULTS"/*.json \
     --dest "$REPORT_DIR" --title "TapDB typed reads"
   ```

## Contribute a result

Open `leaderboard.html` in your report directory. Select a point to see the
exact hardware, software, workload and phase. A measurement download includes
its public configuration. The short first sweep above is useful for diagnosis
and gets no rank.

For a comparable entry, follow the [fixed-client study](STUDY.md) and the
[submission instructions](PUBLISHING.md#contribute-and-rank-a-configuration).
The organizer can combine results without database access. The generated SVG
badge shows a configuration’s rank and the number of entries in its group.

## Compare a TapDB upgrade

The [matched study](MATCHED.md) compares three release and candidate pairs
against one historical W-1 result. It records both the original target and the
median paired throughput ratio. Independent reads, extra driver processes and
PostgreSQL tuning are separate experiments. All workload commands remain opt-in.

## Offline report tests

The predicate cases require TapDB 18 with the API extra.
For a historical 17.0.0 control, use a separate environment and change only
the TapDB requirement in a private copy of the dependency list. Record the
actual installed version for each run. In the 18.0.0 environment, run `python -m unittest discover -s tests -v`
from the kit directory. The report, configuration and backend-specific telemetry
tests use no database or cloud credentials. Live workloads remain opt-in.

## Select a workload

| Work | Accepted examples | What changes |
| --- | --- | --- |
| W-1 · Runtime | `W-1/scope`, `W-1/typed`, `W-1/untyped`, `W-1/skew`, `W-1/cold` | Scope only, typed and untyped exact resolution, 80% of lookups in the first 1%, or a fresh engine per operation |
| W-1 · Plain data | `W-1/payload`, `W-1/independent` | Compare a fresh caller transaction with TapDB's independent reader. Run the two arms separately. The second requires a package with the independent read API. |
| W-2 · Search | `W-2/exact`, `W-2/untyped`, `W-2/common`, `W-2/rare`, `W-2/absent` | Exact and text search with a 50-item limit |
| W-3 · Graph | `W-3/8/1`, `W-3/128/2`, `W-3/1024/1`, `W-3/8192/1`, `W-3/chain/8` | Current graph from a hub or chain, final number is depth. Large hubs need 10,000 records |
| W-4 · History | `W-4/8/1`, `W-4/chain/8` | Same root grammar as W-3 at the captured population boundary |
| W-5 · Identity | `W-5/new`, `W-5/replay` | Commit fresh tenant claims or repeatedly claim one identity, including its first creation |
| W-6 · Creation | `W-6/0`, `W-6/8`, `W-6/96/4096`, `W-6/link`, `W-6/one-prefix`, `W-6/two-prefixes` | Create a root with 0, 8 or 96 children, optionally choose payload bytes, add lineage or alternate with the native generic set template |
| W-7 · Revision | `W-7/hot`, `W-7/disjoint` | Commit guarded changes to one object or rotating objects. Conflicts are reported independently |
| W-8 · References | `W-8/same/8`, `W-8/distinct/1000` | Attach typed external references with lineage, one target or distinct targets per batch, up to 1,000 sources |
| W-9 · Outbox | `outbox`, `turnover` | Separate local delivery and lease commands in [Operations](OPERATIONS.md) |

W-6 two-prefix runs require the native `set/generic/generic/1.0` template and a distinct assigned prefix. W-8 needs TapDB's external-reference templates. The read and write guides cover extended cases with separate commands.

**Mixed traffic writes data.** `mixed` repeats a fixed 20-operation cycle. It uses 40% typed reads, 15% exact searches, 15% current graphs, 5% historical graphs, 10% fresh claims, and 5% each of eight-child layouts, rotating updates and single external links. `mixed-complete` substitutes depth-eight chains for depth-one hubs. `maintenance` is 80% typed reads and 20% rotating updates. Start with the individual families so one expensive operation cannot hide in a mixed average.

## Graph scoring and additional diagnostics

New captures record `dag_scoring=dag-v2/2`. W-3, mixed operations, topology
and snapshot diagnostics count a graph as partial when either
`meta.partial` or `meta.truncated` is true. A cycle blocked without a depth
cap therefore counts once as partial. Both flags together also count once.
Warnings by themselves do not determine completeness. W-4 still uses
the history response’s `complete` field.

Useful throughput counts complete successes by completion time. The primary
latency percentiles cover complete successes by intended time. Successful
partial responses have their own `partial_ms` percentiles. Failure and
conflict latencies remain in `nonuseful_ms`. Reason counts are per response,
so a blocked relationship and a node limit can both appear for one graph.
No response text or selectors enter reason labels.

Historical aggregates retain their recorded rates, latency populations and
partial counts. An unversioned driver could count a partial-only graph as
useful. Its aggregates cannot establish the corrected rate. Compare W-3
growth checkpoints within one scoring version. The W-1 matched protocol
and fixture generation are unchanged.

See [read diagnostics](READS.md#jsonb-and-bounded-lineage) for the opt-in
TapDB 18 search comparison and [growth timing](SETUP.md#population-windows)
for write and storage costs.

## Driver behavior

- `probe` measures a specified number of serial calls. `closed` keeps a fixed number of clients issuing work. `open` schedules requests independently of completion. `curve` uses the highest useful rate from its closed sweep as Q for each workload.
- `--telemetry client` requires only normal runtime access. `--telemetry postgres` adds a separate observer connection, half-second active-session samples, and PostgreSQL counter deltas. Community PostgreSQL reports WAL position deltas. Aurora reports `wal_measurement=unsupported_on_aurora` and omits this counter. It still records session waits, database and relation statistics. Missing WAL data must never be counted as zero. Some counters cover the whole database or cluster. Compare identical observation settings.
- `--pool` is the maximum size of the shared worker pool with zero overflow. The observer is separate. Cold calls use a new connection per active call. The driver uses the supplied target's role and tenant. `--schema-revision` can record a known schema source separately from the client revision.
- A nonzero status means the invocation encountered an error or could not complete the specified operation. Read the recorded disposition. Partial graphs and expected revision conflicts are distinct from unexpected errors. They do not count as complete useful operations. A successful command makes no claim about an acceptable rate.
- Open-loop tests continue to enqueue arrivals under overload. Memory, disk use, and time to drain can increase significantly. Run only on resources dedicated to the experiment. Reset through the owner's normal lifecycle outside this kit.

Use [object-count scaling](STUDY.md#compare-checkpoints-offline) to compare
the same reads from 10,000 through 100 million objects. The `growth`,
`matched` and `report` commands work offline from saved aggregates with
Python's standard library. Run the separate population and measurement
commands only on a dedicated target.
