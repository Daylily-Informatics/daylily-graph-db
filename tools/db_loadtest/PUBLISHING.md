# Publishing a study

The [benchmark archive](results/README.md) gives examples of linking
public aggregates to the client release, schema revision, kit commit,
AWS placement, instance classes and settings behind each measurement.

## Make a public bundle

Use `--out` for the kit's aggregate JSON only. Keep other files in private storage. Labels, source revisions, the optional schema revision and the report title are public text. Choose non-identifying experiment names such as `d2-pool-8`. The user-provided revision identifies the tested source. The driver also records installed distribution versions.

Run this command from the kit directory. Set `RESULTS` to a directory of aggregate JSON files from one or more runs and `REPORT_DIR` to a new directory. The report accepts one JSON object per input or a list of such objects. To regenerate an existing publication, use just its `aggregates.json` as input.

```sh
python -m tapdb_benchmark report \
  --inputs "$RESULTS"/*.json \
  --dest "$REPORT_DIR" \
  --title "TapDB capacity study"
```

Share the entire resulting directory so the downloads in `index.html` work. No database credentials, third-party scripts, network calls or Python web server are needed to read it. The report renderer preserves the input aggregates in full. It is not a general-purpose log redaction tool. Supply only the public kit output.

| File | Use |
| --- | --- |
| `leaderboard.html` | Open locally to compare throughput, latency and pending work. Select a run or point to inspect the configuration or save its rank badge. |
| `configurations.json` | Public settings keyed by run ID, with stage and phase details. Includes runs without timed stages. |
| `measurements.csv` | One row per interval, including compute and database settings, workload, recorded outcome and eligibility. |
| `leaderboard.csv` | One row per eligible submission. The protocol, score, peak stage, rank, group size and badge filename travel with the run ID. |
| `BADGES.md` and `badges` | Markdown links to the scored points and their locally generated SVG rank badges. |
| `environment.csv` | Run-level hardware, placement, client and server settings. |
| `index.html` | Filter measurements by experiment, workload and mode. Bars rescale to the visible selection. Charts show the first visible timed series. Switch to minute windows to see queue growth and drain within that stage. |
| `aggregates.json` | Source of the report, including half windows, queue deltas, stage parameters, component results and available PostgreSQL counters |
| `stages.csv` | One row per measurement interval. Join on `run`, `stage` and `phase`. |
| `halves.csv` | First and second half of each measurement window, used for the latency and throughput criteria |
| `components.csv` | Per-operation counts and latency for each component of mixed workloads |
| `minutes.csv` | Minute detail with warm-up included. The last time bin can be shorter than one minute. |
| `operations.csv` | Population, read or write diagnostics, delivery and backup measurements where present |

Only applicable CSV files are emitted. A blank field means unavailable or inapplicable. Rates are operations/second. Latencies ending in `_p50`, `_p95` or `_p99` use milliseconds for total, service, queue, delay, checkout, context, SQL, lock SQL and close. Statement and row quantiles are counts. Serialization size records the JSON length from the driver. Timing counters overlap.

## Contribute and rank a configuration

1. Use the [study recipe](STUDY.md) on an isolated database. Record public machine classes and placement in the [environment file](SETUP.md). Use a distinct experiment label for each configuration. Record the exact version of the tested client and schema.
2. Set `PUBLIC_ALIAS` to a public contributor name using letters, digits, periods, underscores or hyphens. Start with a letter or digit. Set `RESULTS` to the directory containing your selected driver aggregates and `SUBMISSION` to a new report directory.
3. Build the submission locally. Share only the generated `aggregates.json` with the organizer after reviewing the public fields. A report contains no credentials unless supplied by the contributor. Never supply raw logs or a target configuration as input.

```sh
python -m tapdb_benchmark report --inputs "$RESULTS"/*.json \
  --contributor "$PUBLIC_ALIAS" --dest "$SUBMISSION" --title "TapDB submission"
```

The organizer collects one aggregate file per contribution in `SUBMISSIONS`, using distinct filenames. Set `BOARD` to a fresh directory and leave off the contributor flag so each name stays attached.

```sh
python -m tapdb_benchmark report --inputs "$SUBMISSIONS"/*.json \
  --dest "$BOARD" --title "TapDB community benchmarks"
```

Each distinct run ID contributes one entry per submitted fixed-client configuration. Duplicate IDs fail the build. The run label is display text and may repeat. The organizer chooses the intended submissions. Independent repeats with new IDs are independent entries. Use the matching `run`, `stage` and `phase` keys to connect CSV rows to configurations. The data generator for W-1 through W-8 requires the tiered shape.

### Compare regions and tags

Use **Ranked comparisons** for equal protocols. In **Compare configurations**, select a fixed-client run on each side. Rows show both the load generator and database region, zones, instance types, placement, database patches, pool settings, measurement windows and source versions. Changed settings are highlighted. The client-by-client table pairs shared client counts in order. For example, use a separate runner in each region and the same client schedule, machine classes, database release, topology and pool when studying Virginia and Northern California. A remote runner would also measure the inter-region network. Cache conditions, CPU credits and background load can change between trials.

The driver records the installed Python package independently of the client and schema revision labels. For a released client, pass its explicit release record at capture time or when assembling a single submission with known provenance. For TapDB 16.0.0 use `--release releases/16.0.0.json`. The record supplies the numeric Git tag and full release commit. Use `--kit-revision` for the full commit of the measurement kit. The report does not query Git or infer a tag from a package version. Omit these options when merging other people's attributed submissions. Unknown tags stay unrecorded and do not rank with declared tags. Different releases remain visible side by side outside the rankings.

### Ranking rules

- Start with a complete standalone `closed` sweep of `W-1/typed`. Use the study's 60 seconds of warm-up and 300 seconds of measurement at each point. The score is the highest measured useful reads per second across that exact client schedule. The leaderboard shows p95 and p99 at the scored point. An equal score shares the same place. The first peak in run order supplies the latency if the same score occurs twice in one run.
- Each group matches the driver version, format, TapDB package, revision, recorded tag and release commit, Meridian package, issuance version, schema, worker schedule and order, tier, overflow policy, workload, timing, offset, telemetry and latency population. Pool sizes, machines and database engines may differ. The settings are part of the submission. Compare a single 16-client study with other single 16-client studies. A 16-client point taken from a longer sweep has a different history.
- Failed or incomplete sweeps, conflicts, partial outcomes, probes, independent arrivals and other durations stay visible outside the rankings. Work in flight at a measurement boundary is recorded separately. The first qualifying entry receives a baseline badge showing rank 1 of 1. Entries are self-reported and do not certify production capacity.
- When a new entry is accepted, regenerate the entire board from all accepted aggregate files. Keep each original run ID. The stable badge name is the run ID followed by `.svg`. Copy the matching linked image from `BADGES.md` and make both URLs relative to the approved board location. Updating a hosted board at the same location refreshes linked badges. A downloaded SVG is a snapshot. The kit performs no upload, push or recurring run.

## Keep private inputs separate

| Safe for this publication | Private operator evidence |
| --- | --- |
| Public run labels, software versions, aggregate durations and counts, public source revisions | Native target configs, secret material, registries, profile grants, actual endpoint and service names |
| Machine class, resource sizes, broad placement and telemetry mode | Local paths, role and tenant identifiers, per-object dataset indexes, boundary files, output streams |
| Summary of the backup phase and inventory limits | Native backup and restore files, private attribution, receipt journals, archives and full errors |
| Aggregated workload outcomes, rates and queue depth | Raw event files and private debugging material |

The kit never posts data to an external service. Publish through the selected project channel only after deciding which public artifacts belong there.

## Plot labeling

Give every plot and each panel a descriptive title. Label each axis with its
quantity and units directly on the plot. Include secondary axes and color
scales. Use the category name for a categorical axis. Identify counts, ratios
and percentages explicitly. These rules apply to interactive views and exports.

## Write the result in context

Include `environment.csv` and `aggregates.json` with the offline report.
Cloud placement and instance classes are operator-supplied. Server settings
and host resources are collected outside the timed interval. On burstable
instances, report credit balances over the measured window if available.

- State the workload, client and schema revisions, server version, host classes, worker and pool counts, data shape, timings, offsets and measurement method. Name any overlapping work, storage differences or changes in driver behavior.
- Report errors, conflicts and truncation alongside successful throughput. Give queue depth at the end of each offered rate, p95 and p99 from the scheduled arrival, and whether the recovery condition held. Include the first affected interval and the preceding stable one when supported.
- Name the precise evidence budget or rejection when reporting recovery. Separate successful capture, plan and isolated restore from a production readiness claim.
- Keep the full aggregate data and the kit revision together. Publish a conclusion only at the resolution of the experiment. If two runs disagree about saturation, describe both.

A useful headline states what ran, the measured rate at the tested concurrency, the first degraded observation and any important uncertainty. For example, the local D-2 fixed-client sweep peaked at 16 clients with an eight-connection pool. The two independently scheduled runs at the same high rate behaved differently, so that rate does not establish a universal limit.
