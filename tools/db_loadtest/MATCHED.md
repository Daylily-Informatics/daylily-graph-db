# Measure a TapDB upgrade on unchanged hardware

[Historical matched runs](results/earlier-2026-12/README.md#version-comparisons)
compared 16.0.0 and a 16.x development build. The [separate growth study](results/virginia-2026-12/README.md)
used that development build and 18.0.0 on larger hosts. Keep those two baselines separate.

Use this comparison to answer two questions. Does a package upgrade deliver twice
the historical throughput while preserving tail latency? How much faster is the
candidate than the release measured alongside it?

The [leaderboard](PUBLISHING.md) ranks configurations within a release. Its
ranking intentionally permits different hosts and pool sizes. A matched study
requires the same conditions in both arms. It produces a separate score.

## Choose the baseline and candidate

Use a dedicated, non-production [tiered dataset](SETUP.md) of 10,000 objects.
Keep the server, schema, issuer, tenant, role, data, placement and telemetry
unchanged. Use the same runner with two isolated Python environments. Install
16.0.0 in A for the historical comparison below and 18.0.0 in B. Use the
same Python version, dependency pins and kit checkout. For A, change only
the TapDB pin in a private copy of the kit requirements. For B, use the
pinned requirements or supply the exact wheel under evaluation. A separate
17.0.0 control needs its own matching release record. Keep that comparison
separate from the 16.0.0 reference below.

The Virginia reference used `W-1/typed`, release 16.0.0 at
`178896dd8ee4eafdf40a99e2e7e7261b3e3b2ce9` and kit revision
`b766b6cc6e7a432fe9d968986bca06369c290e74`. It completed **189,877** reads
in 300 seconds on a t3.medium runner and a db.t4g.medium Aurora PostgreSQL
18.6.2 writer in us-east-1a. To study a different setup, supply a matching
16.0.0 reference for that environment and identify the result separately.

## Capture the six trials

Live runs are opt-in and separate from kit tests and CI. The commands below
issue actual reads. Set `BASELINE_PYTHON` and `CANDIDATE_PYTHON` to the absolute
paths of the two Python executables. Set `KIT_DIRECTORY` to the absolute kit
directory and work there. Use the same absolute `TARGET_CONFIG`, `ENVIRONMENT`,
`PRIVATE_STATE` and `RESULTS` paths from [setup](SETUP.md) in both arms.
Set `KIT_SHA` to the full commit for the kit, `CANDIDATE_SHA` to the tested
package commit and `SCHEMA_REVISION` to the original schema revision.

```sh
run_tapdb_study_arm() {
  local interpreter="$1" revision="$2" label="$3"
  shift 3
  "$interpreter" -m tapdb_benchmark \
    --config "$TARGET_CONFIG" --environment "$ENVIRONMENT" \
    --state "$PRIVATE_STATE" --out "$RESULTS" --pool 16 \
    --revision "$revision" --schema-revision "$SCHEMA_REVISION" \
    --kit-revision "$KIT_SHA" --label "$label" "$@"
}
run_tapdb_control() {
  run_tapdb_study_arm "$BASELINE_PYTHON" 16.0.0 "$1" \
    --release "$KIT_DIRECTORY/releases/16.0.0.json" closed \
    --work W-1/typed --size 10000 --clients 16 --offset 765 \
    --telemetry postgres --warm 60 --seconds 300
}
run_tapdb_candidate() {
  run_tapdb_study_arm "$CANDIDATE_PYTHON" "$CANDIDATE_SHA" "$1" closed \
    --work W-1/typed --size 10000 --clients 16 --offset 765 \
    --telemetry postgres --warm 60 --seconds 300
}
run_tapdb_control a1 && run_tapdb_candidate b1 &&
run_tapdb_candidate b2 && run_tapdb_control a2 &&
run_tapdb_control a3 && run_tapdb_candidate b3
```

Each invocation starts a fresh single driver with 16 clients, 16 pool slots,
zero overflow and one observer. Selector position starts at zero. A fresh
60-second warm-up precedes each 300-second window. Trials run sequentially in
AB, BA, AB order. Use no diagnostic, execution or tuning flags here. Keep all
results, including failed and incomplete runs. A tagged candidate can use its
own release record. An untagged build carries its commit only.

## Compute the result offline

Set `REFERENCE` to the historical public aggregate JSON or a report's
`aggregates.json` and `REFERENCE_RUN` to its exact run ID. The Virginia ID is
`a8f6181627ff4b5ea7e575723b2925c3`. Set `A1` through `A3` and `B1` through
`B3` to the absolute single-run JSON paths printed by the driver and
`MATCHED_REPORT` to a new directory. Each flag names A then B, even in pair 2.

```sh
python -m tapdb_benchmark matched \
  --historical "$REFERENCE" --historical-run "$REFERENCE_RUN" \
  --pair "$A1" "$B1" --pair "$A2" "$B2" --pair "$A3" "$B3" \
  --dest "$MATCHED_REPORT"
```

The report keeps all seven selected records. Open `index.html` for the paired
table, `matched.json` for exact scores and `configurations.json` for each run's
conditions. The comparison requires the same recorded historical conditions
and the same current kit and complete environment for all six trials. A mismatch
or ineligible trial stops scoring. Use the ordinary report for unmatched runs.

* **Historical target.** Each candidate must complete at least twice the
  historical count in 300 seconds, with p95 ≤ 39.77 ms and p99 ≤ 49.52 ms.
  The Virginia target is 379,754 reads. Each pair shows its own
  `historical_ratio` and `meets_objective`.
* **Paired comparison.** Divide B's useful completions by A's in each pair.
  `median_paired_ratio` is the middle of the three ratios. The
  `median_at_least_2x` field answers the second question independently.
* **Timing.** Count complete successes by end time. Compute nearest-rank
  latency over complete successful arrivals by intended time, including
  queueing and any final drain. A closed loop can have work outstanding at
  cutoff. Report CPU credit windows and changing host conditions alongside the
  measurements when available. The ratio alone cannot establish the cause.

## Attribute gains separately

Use the same capture helper with a distinct label and change one condition at
a time. These diagnostics have no place in the paired upgrade score.

| Question | Workload and options after `closed` |
| --- | --- |
| Does the independent API help? | Use `--work W-1/payload` for `get_object` in a fresh session and `--work W-1/independent` for `read_object` on the candidate. Both deliver plain data. |
| What do library workers contribute? | Compare `--execution-processes 1` and `--execution-processes auto` with `--execution-workers 16` on the independent arm. Explicit counts split the total number of callers and pool slots. |
| Would a different application layout help? | Use `--work W-1/typed --processes 2` on both releases. This diagnostic accepts a single untuned closed point. Both processes share one selector sequence, one start time and one observer. Each owns its share of the connections. |
| Which settings help? | On a supporting candidate, choose one of `--work-mem-kb N`, `--max-parallel-workers-per-gather N` or `--query-cache-size N`. The first two set PostgreSQL connection defaults. The third is a statement cache target in entries per engine. Zero disables this cache. |

Example for the independent arm using the same isolated setup and candidate:

```sh
run_tapdb_study_arm "$CANDIDATE_PYTHON" "$CANDIDATE_SHA" independent-auto \
  closed --size 10000 --work W-1/independent --clients 16 --offset 765 \
  --execution-processes auto --execution-workers 16 \
  --telemetry postgres --warm 60 --seconds 300
```

Independent reads include dispatch and the return trip in their elapsed time.
Both plain-data arms omit caller SQL timing because workers may run elsewhere.
The report shows actual process counts, per-process pool slots and CPU seconds
for each stage. Combined CPU includes parent and worker time across warm-up
and measurement. Library CPU is the change in the latest cumulative worker
samples. The separate scheduled-arrival clock is outside client CPU. The
reducer merges individual events from all drivers before computing percentiles.
Keep the raw event streams private.
