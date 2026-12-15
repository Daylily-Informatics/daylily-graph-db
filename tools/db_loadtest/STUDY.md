# Reproduce a capacity curve

[See the recorded checkpoints](results/virginia-2026-12/README.md)
before choosing a target size. The historical comparison ends at 1,000,000
objects. The 10,000,000 and 100,000,000 tiers are additional choices.

For a size sweep, use the [growth driver](growth.sh) with a dedicated
seeded target and private state from [setup](SETUP.md). It writes permanent
synthetic objects, twice as many lineage links, and native audit history.
The largest run can take weeks and incur significant storage and I/O charges.
It never runs in CI. Set the following variables explicitly in the kit shell.

```bash
export TARGET_CONFIG ENVIRONMENT PRIVATE_STATE RESULTS REVISION SCHEMA_REVISION KIT_REVISION
export POPULATION_WORKERS=8 STUDY_LABEL=growth
# For a tagged client also export RELEASE_RECORD with its absolute release JSON path.
bash growth.sh populate 10000 1000000
```

Use `measure` instead of `populate` only when the first requested tier is
already complete. The last argument selects the last tier. Both endpoints
must be powers of ten from 10,000 through 100,000,000. Each completed tier
records typed reads, exact search, the original eight-child graph at depth
32, and rare-text search in separate processes. Each uses 16 clients,
16 pool slots, offset 765, 60 seconds of warm-up and 300 seconds measured.
Compare each workload to its own baseline and retain partial responses and
errors. A failure stops the driver. Preserve a pending dataset for recovery.
Do not replay an interrupted load.

### Compare checkpoints offline

Use the aggregate files from one study. Keep private dataset indexes and
connection settings out of the report. Choose a new destination for each
snapshot. A completed baseline supports a partial report during growth.

```bash
python -m tapdb_benchmark growth --inputs "$RESULTS"/"$STUDY_LABEL"-*.json \
  --dest "$GROWTH_REPORT" --title "TapDB read performance by object count"
```

Open the generated `index.html`. Each row links to its recorded host,
database, client and build configuration. The report also writes
`growth.csv` for plots and `growth.json` for the measured brackets. Use
separate reports for different hardware, concurrency or software revisions.

The kit records `selector_index` for measured runs. Use the same mapped
index from the first tier onward. Older growth runs that switched from a
list at 10,000 to mapped access at 100,000 include that change in the
end-to-end result. Keep their original records and qualify any inference
about the database at that step.

* Compare useful operations per second against the same workload at 10,000
  objects. Flag an early warning when both measured halves fall at least
  20% below that reference. This is a descriptive convention, not a service SLA.
* Use the existing latency and capacity rules below, substituting object
  count for offered rate. The latency rule needs a repeat at the next size.
  At the final tier inspect the raw p95 even when confirmation is unavailable.
* Keep partial graphs, failed calls and missing latency visible. A graph
  uses the same hub across tiers. This isolates database growth from changes
  in neighborhood size. These are fixed-concurrency library reads. They
  cannot establish application capacity, maximum writer load or an exact
  object limit between two measured sizes.

## Historical study

Use the [installation and shell function](README.md) and [native setup](SETUP.md). Each operator brings a private configuration with assigned registry inputs. Keep the client, schema, tenant policy, seed shape, worker placement and sampling mode fixed across comparable points. Run on a dedicated backend. Use a fresh target for each independent write or recovery condition. Repeat read-only measurements on a known dataset if that matches the question.

## Reference experiment

| Variable | Local study |
| --- | --- |
| Host | One arm64 Darwin host with 10 logical CPUs and 32 GiB RAM. PostgreSQL and the load generator shared it with other work. |
| Server | PostgreSQL 16.13. The reference population used one explicit primary tenant, canonical issuance profile version 1, a 1 KiB payload and two business links per record on average. |
| Tiers | D-1 has 1,000 records. D-2 has 10,000. D-3 has 100,000. D-4 has 1,000,000. The population count excludes templates and system records. |
| Full timed series | W-1 typed resolution at D-2. The earlier driver ran [b8c2887](https://github.com/Daylily-Informatics/daylily-tapdb/commit/b8c28874833aca84813ba1c0e66b35ea6c409b55). The portable pool comparison used [21c740a](https://github.com/Daylily-Informatics/daylily-tapdb/commit/21c740afc18f9714c6641bd4893a58f3d9f1974a). |
| Timing | 60 seconds warm-up, 300 seconds measured per point. The hold measured 2,700 seconds after warm-up. Offset 765 except where specified. |
| Other workloads | Short probes, focused sweeps and diagnostics on different snapshots. Duration, size and revision are recorded per observation. Only compare matched cases. |
| Historical sources | Baseline 14.2.9 used Meridian 1.0.1. The earlier development series used Meridian 2.0.1. The Virginia control used TapDB 16.0.0. This kit uses TapDB 18.0.0 and Meridian 2.1.0. Report new runs separately. Do not apply the setup commands to a 14.x database. |

A rerun reproduces the workload and measurement method. It cannot replay historical operating-system scheduling, cache contents or unrelated host traffic. The portable runner compresses events during the closed-client run. The earlier fixed-client measurements compressed them after each step. The portable population path uses one writer. Treat the local numbers as reference observations.

## Run with your own backend

To start from the 1,000-object example, grow once to 10,000. For a new empty study, you may request 10,000 directly. If D-2 is already populated, start at the closed sweep.

```sh
run_tapdb_benchmark populate-d2 1 populate --shape tiered --size 10000
```

**1. Calibrate.** Hold the worker pool at eight and sweep the number of active callers. Include the time waiting for a connection when assessing request latency.

```sh
run_tapdb_benchmark d2-closed 8 closed --size 10000 --work W-1/typed \
  --clients 1 2 4 8 16 32 64 --offset 765 --warm 60 --seconds 300 \
  --telemetry postgres
```

**2. Schedule independent arrivals.** Set `Q` to the largest observed `goodput` (useful operations/s) across the matching closed sweep on **your own target**. Consult `result.stages[].intervals[0]` in the aggregate or the Useful/s column of the report. Eight workers process the queue. Each rate multiplies Q. Backlog carries across phases until the final drain.

```sh
run_tapdb_benchmark d2-scheduled 8 open --size 10000 --work W-1/typed \
  --workers 8 --offset 765 --q "$Q" --rates .10 .25 .50 .70 .85 1 1.15 .10 \
  --warm 60 --seconds 300 --telemetry postgres
```

Alternatively, `curve` performs calibration and scheduled arrivals in one invocation using `--clients`, `--workers` and `--rates` without `--q`. Its selector counter continues across stages. The two commands above restart the selector counter between runs, matching the independent study runs.

**3. Refine the region of interest.** The reference study added 92.5% and 107.5% steps and changed the key offset. Report a range when the evidence only brackets a change. Show disagreements between runs.

```sh
run_tapdb_benchmark d2-refine 8 open --size 10000 --work W-1/typed \
  --workers 8 --offset 3421 --q "$Q" --rates .10 .70 .85 .925 1 1.075 1.15 .10 \
  --warm 60 --seconds 300 --telemetry postgres
```

**4. Hold one rate.** The study used 1.15 × 1,861.73/s after its second ramp. Choose `HOLD_FACTOR` from your observed stable region. The original factor was 1.15. A single long phase measures persistence of queue growth and latency. It contains no recovery phase.

```sh
run_tapdb_benchmark d2-hold 8 open --size 10000 --work W-1/typed \
  --workers 8 --offset 6923 --q "$Q" --rates "$HOLD_FACTOR" \
  --warm 60 --seconds 2700 --telemetry postgres
```

**5. Change only the pool.** Keep the same D-2 population. Each command starts a separate process. Use the same software, client count and measurement windows.

```sh
for connections in 4 8 16
do
  run_tapdb_benchmark "d2-pool-$connections" "$connections" closed \
    --size 10000 --work W-1/typed --clients 16 --offset 765 \
    --warm 60 --seconds 300 --telemetry postgres || break
done
```

For other workload families choose selectors from the [catalog](README.md). For example, compare `W-3/8/1` and `W-3/8192/1` with `probe` first. The native graph limits can yield only partial responses at a large hub. A zero useful peak cannot calibrate an arrival curve. Record that outcome. Follow [Read diagnostics](READS.md) for frozen history across tiers.

## How to read a result

| Question | Evidence |
| --- | --- |
| Did a request finish usefully? | It succeeded and returned a complete result. Expected conflicts, partial graphs and unexpected outcomes stay visible separately. |
| Is demand exceeding service? | Compare scheduled offers, worker starts, useful completions and the growth of unfinished work. Time waiting for a worker counts toward total latency. |
| Where is the time? | Compare scheduler delay, queue, worker, pool checkout, transaction context, SQL and close time. SQL overlaps other intervals. Adding percentiles does not recover end-to-end latency. |
| Where did latency change? | Each half of a phase has a p95 at least twice that of the first measurement and the next higher phase repeats it. The reported bracket spans the preceding step and the first affected step. |
| Where did throughput degrade? | In each half, useful completions fall below 95% of worker starts with positive backlog growth, or unexpected outcomes reach 1% of starts. A queue can grow before this rule fires. |
| Did the downshift recover? | For minute-aligned runs ending at the initial rate, require two consecutive whole minutes with p95 within 20% of the median measured reference minute and end backlog within its observed range. The elapsed time starts at the downshift. A cleared queue alone does not satisfy the criterion. |

Per-request percentiles are nearest ranks over complete requests assigned by intended time. Throughput uses the completion window, even if a request was scheduled in a previous window. Rates exclude warm-up. The minute rows include warm-up. A stage's final drain is reported separately. Each new process begins with its own pool and operation sequence. Empty findings mean the applicable rule did not produce a bracket or time.

## Recovery and outbox

For recovery use `populate --shape recovery --size 7904` on a fresh dedicated target. Run [native create, plan and isolated restore](OPERATIONS.md). Grow the **source** with `populate --shape recovery --size 7920`, then use a new backup trial number. Compare receipt bytes, counted rows, refusal reasons, peak child RSS and retained sequence floors. A refusal records a boundary. Only successful archives qualify as restore points. Never change inventory limits to make a trial complete.

Run W-9 with only the local callback against a separate disposable outbox. The work excludes downstream network time and the delivery behavior of any consumer service.
