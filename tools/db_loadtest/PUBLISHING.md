# Publishing a study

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
| `index.html` | Filter measurements by experiment, workload and mode. Bars rescale to the visible selection. Charts show the first visible timed series. Switch to minute windows to see queue growth and drain within that stage. |
| `aggregates.json` | Source of the report, including half windows, queue deltas, stage parameters, component results and available PostgreSQL counters |
| `stages.csv` | One row per measurement interval. Join on `run`, `stage` and `phase`. |
| `halves.csv` | First and second half of each measurement window, used for the latency and throughput criteria |
| `components.csv` | Per-operation counts and latency for each component of mixed workloads |
| `minutes.csv` | Minute detail with warm-up included. The last time bin can be shorter than one minute. |
| `operations.csv` | Population, read or write diagnostics, delivery and backup measurements where present |

Only applicable CSV files are emitted. A blank field means unavailable or inapplicable. Rates are operations/second. Latencies ending in `_p50`, `_p95` or `_p99` use milliseconds for total, service, queue, delay, checkout, context, SQL, lock SQL and close. Statement and row quantiles are counts. Serialization size records the JSON length from the driver. Timing counters overlap.

## Keep private inputs separate

| Safe for this publication | Private operator evidence |
| --- | --- |
| Public run labels, software versions, aggregate durations and counts, public source revisions | Native target configs, secret material, registries, profile grants, actual endpoint and service names |
| Machine class, resource sizes, broad placement and telemetry mode | Local paths, role and tenant identifiers, per-object dataset indexes, boundary files, output streams |
| Summary of the backup phase and inventory limits | Native backup and restore files, private attribution, receipt journals, archives and full errors |
| Aggregated workload outcomes, rates and queue depth | Raw event files and private debugging material |

The kit never posts data to an external service. Publish through the selected project channel only after deciding which public artifacts belong there.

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
