# Reproduce the independent read diagnostics

Use a dedicated TapDB 15 target and the **tiered** dataset. Supply the exact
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
