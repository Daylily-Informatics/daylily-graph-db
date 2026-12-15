# Reproduce the independent read diagnostics

[Recorded diagnostics and plan nodes](results/index-2026-12/README.md)
show the distinction between a single-client median and sustained throughput.

Use a dedicated target and the **tiered** dataset. The original diagnostics
used TapDB 15. The text and predicate diagnostics require TapDB 18. Supply the exact
current tier as `--size`. These diagnostics explain where time goes during
individual operations. Use the load runner for throughput and saturation.

**Two commands change the database.** Each `read-topology` run commits
20 additional objects and 20 lineage edges. Each completed `read-revisions`
run commits 200 updates to two existing objects. Run those cases after
read-only measurements or on separate dedicated targets. Their changes and
audit history persist, including committed batches from interrupted runs.

## Run a case

Use the absolute path variables and installed revision from the setup guide.
Choose a public label for each experiment. For example, after populating
10,000 objects, run the search diagnostic with one runtime connection.

```sh
python -m tapdb_benchmark \
  --config "$TARGET_CONFIG" --environment "$ENVIRONMENT" --state "$PRIVATE_STATE" --out "$RESULTS" \
  --label search-10000 --revision "$REVISION" --pool 1 \
  read-search --size 10000
```

Replace the last line with a case below. Choose the pool explicitly for
each run. The owner and web transaction studies used a pool of eight with
zero overflow.

| Command at 10,000 objects | Measurement |
| --- | --- |
| `read-search --size 10000` | W-2 exact, untyped, common, rare and absent searches |
| `read-graph-plans --size 10000 --repeat 4` | Compare endpoint loading and reverse-edge reuse on the same snapshot |
| `read-text --size 10000 --repeat 9` | TapDB 18 text predicates on matching pages |
| `read-predicates --size 10000 --repeat 10` | TapDB 18 JSONB, lineage and combined filters |
| `read-topology --size 10000` | W-3 cycle and diamond construction followed by three traversal views |
| `read-revisions --size 10000` | W-4 selected and unrelated revision histories |
| `read-owners --size 10000` | ID-12 local, directory-restricted, all-target and service-qualified resolution |
| `read-snapshot --size 10000` | F-13 default versus read-only repeatable-read graph transactions |

Every database operation runs through the configured runtime service with
the same primary tenant, additional claims and global visibility as the
workload runner. Each operation gets its own request ID and operation label.
Aggregate cells contain measurements only. A failed diagnostic returns exit
code 2 with an error class and any completed cells. Keep the configuration,
private dataset and saved history boundaries out of shared results.

## Compare history across growth

1. Immediately after the 10,000-object population, capture a fresh boundary
   with the following command. The new file must be inside the private
   state directory. Existing files are never overwritten.

   ```sh
   python -m tapdb_benchmark \
     --config "$TARGET_CONFIG" --environment "$ENVIRONMENT" --state "$PRIVATE_STATE" --out "$RESULTS" \
     --label capture-10000 --revision "$REVISION" --pool 1 \
     read-capture --size 10000 --boundary "$PRIVATE_STATE/d2.boundary"
   ```

2. Grow the same tiered dataset to 100,000 objects. Keep the old boundary
   file in place. For the million-object comparison, grow again using the
   same target and private state.
3. Read the same two hubs at the saved boundary and at the current
   population boundary. Supply the new size, shown here for 100,000.

   ```sh
   python -m tapdb_benchmark \
     --config "$TARGET_CONFIG" --environment "$ENVIRONMENT" --state "$PRIVATE_STATE" --out "$RESULTS" \
     --label asof-100000 --revision "$REVISION" --pool 1 \
     read-asof --size 100000 --boundary "$PRIVATE_STATE/d2.boundary"
   ```

The frozen and wide cases use the saved time point. The 8- and 128-neighbor
cases use the larger tier's time point. Each cell times a single depth-one
graph projection bounded at 250 nodes, including its transaction and JSON
serialization. `asof_size` identifies the tier at capture. The new population
boundary reflects the end of population and excludes subsequent writes.

## Interpret the measurements

- **Search** reports medians across three requests per case, each capped
  at 50 results. Timings exclude the PostgreSQL statistics reads. The
  `rows` metric adds sequential tuple reads and index tuple fetches from
  `pg_stat_xact_user_tables` for instances, lineage and templates in the
  configured schema. It counts work including repeated visits. The
  `returned` metric counts response items. PostgreSQL must expose table
  statistics for these counters to be meaningful.
- **Topology** compares a 16-node ring and four-node diamond. Each view
  takes three samples. The descendant query admits up to 250 rows.
  Bidirectional lineage and the acyclic graph payload use depth eight.
  The payload caps output at 250 nodes and 500 edges. Inspect the edge,
  warning and truncation metrics alongside latency.
- **Revisions** measures the original seed, then adds 1, 9 and 90 guarded
  updates to that seed. It repeats those increments on an unrelated
  record while retaining the first 100 updates. Each cell reads the same
  seed at a fresh boundary. Update and boundary-capture time are excluded.
- **Owner selection** requires TapDB's `api` extra. It uses 25 persisted
  objects and eight logical partitions of one database, selected by integer
  UID modulo eight. The benchmark mounts the public DAG API in memory
  before timing. It opens no HTTP listener. Each admitted lookup uses
  runtime SQL. The four cases compare direct local lookup, a one-entry
  directory, all eight entries, and an explicit service ID in the full
  directory. Calls are totals. Latencies are the median and nearest-rank
  p95. Network, remote authentication and manifest creation are excluded.
- **Snapshot timing** requires at least 10,000 objects. It alternates which
  transaction mode runs first in each pair. A depth-eight component uses
  20 pairs. The 128- and 8,192-neighbor hubs use ten and five depth-one
  pairs. `held_ms` spans first SQL through rollback, `pool_ms` spans checkout
  through checkin, and `total_ms` spans the web session. These are medians.
  The command uses one graph operation per transaction on the configured
  runtime engine and excludes HTTP handling and web pool initialization.

## JSONB and bounded lineage

Use the candidate with its API extra, the configured runtime role and an
unchanged tiered fixture. Select `read-predicates --size 10000 --repeat 10`
as the command in the example above. The repeat count is explicit. Each
sample uses a fresh read-only repeatable-read transaction with the configured
tenant scope. No indexes, grants, records or relationships are changed.

| Case | Measurement |
| --- | --- |
| `jsonb` | Apply the native property predicate alone to live instances and select up to 50 ordered UIDs plus one pagination lookahead. Only counts leave the worker. |
| `lineage/direct/unfiltered` and `lineage/multi-hop/unfiltered` | Use the combined service with no endpoint predicates. Follow outgoing `contains` links, capped at 250 nodes, 500 edges and 50 items. |
| Filtered direct and multi-hop | Repeat those bounded traversals with each endpoint predicate. Positions 30 and 16 in the private index reach position 31 in one and eight hops, respectively. |

Each family uses the fixture’s persisted `properties.payload`. The rare
case uses exact equality, common uses key existence, and absent compares
with a non-hex value. Text cases use the first 32 characters, the first
character and a non-hex fragment. Rare can have more than one match because
the random stream starts again in the second tier. Read `returned` and
`has_next_page` alongside the intended selectivity. A next page is normal
for a bounded page. Traversal truncation contributes only to partial counts
and latencies. A complete empty page is a successful operation.

The aggregate reports nearest-rank complete and partial p50, p95 and p99
in milliseconds, median per-table tuple reads, index fetches and scans,
and complete calls divided by summed call seconds. The latter is a serial
service rate. It excludes transaction setup and counter reads. Use the
closed driver for capacity measurements. The JSONB case projects only UIDs.
Combined cases include traversal and response projection. Compare filtered
and unfiltered walks at the same depth. Their times cannot be subtracted to
derive an exact server-side predicate cost.

For index comparisons, use distinct labeled targets with the same client,
fixture, machine, runtime role and telemetry. Record the selected index
configuration and the owning migration’s build elapsed time separately.
`index-storage` reports total index bytes per instance and lineage table.
Compare those totals across targets alongside [write intervals](SETUP.md#population-windows).
An index’s presence alone does not establish that a particular predicate
used it. Keep the index default undecided until the costs have been measured.

## Compare text predicates on TapDB 18

Use the opt-in command below on the unchanged synthetic fixture. Choose a
multiple of three repetitions to give each strategy equal time in first
position. The matched 16 and 17 controls continue to use their own libraries.

```sh
python -m tapdb_benchmark \
  --config "$TARGET_CONFIG" --environment "$ENVIRONMENT" --state "$PRIVATE_STATE" --out "$RESULTS" \
  --label text-10000 --revision "$REVISION" --pool 1 \
  read-text --size 10000 --repeat 9
```

The diagnostic runs each term with three SQL shapes in the same read-only
snapshot under the configured runtime role. It compares the first two pages,
when available, including order and continuation. A disagreement fails the
diagnostic. Selectors, individual results and cursors remain private.

| `text_strategy` | SQL shape |
| --- | --- |
| `candidate` | Default in TapDB 17 and 18. An index-compatible candidate predicate precedes individual field matching for eligible terms. |
| `guarded` | TapDB 16 guarded CASE with concat_ws for simple literal terms. |
| `fields` | Individual ILIKE comparisons without a candidate expression. |

The output separates rare, common, absent, short, wildcard, escaped and Unicode
terms. Compare pages per second, latency in milliseconds and table-read counters
by page. These times cover the search call inside the open transaction. They
exclude connection setup, table counters and result comparison. A fast first
page does not establish the cost of traversing the entire result set.

The storage cell reports the operator-managed instance trigram index's presence,
validity and bytes. Presence does not establish that PostgreSQL used it.
Compare separately labeled runs with and without the index on matched fixtures.
Record write performance and operator build duration separately. This command
never installs an index or changes default search behavior.


## Compare graph traversal costs

The TapDB 18 diagnostic `read-graph-plans` rotates four combinations of
joined or select-in endpoint loading, with and without reusing reverse edges.
Run it only on an explicitly selected synthetic study. Record the revision,
tier and environment with the output. Compare complete payloads within one
snapshot, then compare page rows, reused rows, reference reads, SQL count
and elapsed milliseconds. Encoding and hashing are nested in revision timing.
Do not sum overlapping spans. A partial or truncated result cannot establish
a gain in complete graph throughput. Joined endpoint loading with reuse off
remains the default pending paired measurements.
