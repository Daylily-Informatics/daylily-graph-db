# Write diagnostics

Use a dedicated disposable TapDB target and the [setup procedure](SETUP.md). These commands commit real templates, records, audit revisions, typed references and lineage when the associated operation writes. They never delete the results or reset sequences. Keep the operator inputs, generated templates and private dataset index separate from the shareable aggregate directory.

| Command | Question | Inputs |
| --- | --- | --- |
| `write-templates` | Which child definitions make the comparison possible? | An absolute private pack directory and the assigned instance prefix. This command generates files only. |
| `write-layout` | How much work does applying a changed child override add? | Standard pack and the six optional definitions below |
| `write-allocator` | How many profile accesses, table changes and audit rows does each operation incur? | Standard pack and the matching tiered dataset |
| `write-contention` | How do common source or target endpoints affect external-reference throughput? | Tiered dataset and seeded native external-reference templates |

Use the absolute path variables and revision from [setup](SETUP.md). The label and revision are public. Use them for the experimental condition and the actual TapDB revision. Keep database and operator details out of both. The following shell function uses the configured pool for all three diagnostics.

```sh
run_tapdb_write_diagnostic() {
  python -m tapdb_benchmark \
    --config "$TARGET_CONFIG" --environment "$ENVIRONMENT" --state "$PRIVATE_STATE" --out "$RESULTS" \
    --label write-diagnostics --revision "$REVISION" --pool 8 "$@"
}
```

## W-6 child defaults and layout overrides

Generate the standard pack first. To add the optional F-15 definitions, use the same private pack directory and a prefix explicitly assigned for the six additional template coordinates. The generator creates a new layout file without replacing an existing one. The native seeding command applies TapDB's issuance policy and writes the templates.

```sh
run_tapdb_write_diagnostic write-templates --path "$PACK_DIR" --prefix "$INSTANCE_PREFIX"
tapdb --config "$TARGET_CONFIG" db data seed -c "$PACK_DIR" --include-workflow
```

Run the comparison after seeding. The standard root-only series template provides the control. The four other cases cross 8 and 96 children with two supported ways to provide identical child property values.

```sh
run_tapdb_write_diagnostic write-layout --repeat 4
```

- `initial` places `placement=block` and `material=polymer` in the child template defaults.
- `override` starts from an empty property set and supplies those values in the parent layout's child override. The native factory decides when to update a child.

Each transaction uses a fresh factory and a 1 KiB text property on the root. The default sweep records four transactions for each of five cases. `factory_ms` includes factory construction and the create call. Compare `instance_updates`, `audit_inserts`, `flushes` and `profile_scans` for the two paths at the same child count. The histories differ, so a latency improvement alone does not establish that the two write paths are interchangeable.

## Allocator and audit access

Use the exact `--size` of the current tiered dataset. This example uses the first tier.

```sh
run_tapdb_write_diagnostic write-allocator --size 1000 --repeat 4
```

The seven cells cover scope only, typed lookup, revision-checked update, single creation, one lineage edge, an 8-child layout and a 96-child layout. The first two scopes roll back without mutations. Each other sample commits independently. The update and lookup samples start at index 10 in the private dataset. The edge samples start at indexes 40 and 61, advancing both positions once per sample. A fresh relationship label distinguishes repeated runs.

### Reading the serial cells

Each scalar measurement is a median over the completed repetitions of a case. Both serial commands read `pg_stat_xact_user_tables` in the configured schema immediately before and after each operation, on the same transaction. They leave database settings unchanged. PostgreSQL statistics collection must be available for these counters to be meaningful.

| Field | Meaning |
| --- | --- |
| `context_statements`, `operation_statements`, `sql_calls` | SQLAlchemy cursor calls during context setup, during the operation, and their sum. The two counter reads and commit are excluded. |
| `template_reads`, `instance_writes`, `link_writes`, `update_statements` | Client statement categories. A statement can affect more than one row. |
| `flushes` | ORM flushes while the operation is active |
| `factory_ms`, `operation_ms` | Elapsed milliseconds for the layout factory or allocator operation. The allocator includes its final flush. |
| `profile_*`, `instance_*`, `lineage_*`, `audit_*` | Per-transaction changes in scans, rows read, inserts and updates for the issuance profile, object, lineage and audit tables. `rows_read` adds sequential visits and index tuple fetches. Repeated visits count separately. |

`profile_scans` measures access to one table. It cannot establish a sequence wait, a cache miss or the number of distinct allocated identities. Database triggers can produce work that is absent from the client statement counts.

## W-8 endpoint contention

With 1,000 indexed objects the defaults use 64 transactions of eight assertions at both one and eight workers. There are three independent cells per worker count.

```sh
run_tapdb_write_diagnostic write-contention --size 1000 \
  --workers 1 8 --batches 64 --batch-size 8 --offset 128 --shared-offset 16
```

To reproduce the original D-3 source ranges, select a matching 100,000-object dataset and use the following invocation instead.

```sh
run_tapdb_write_diagnostic write-contention --size 100000 \
  --workers 1 8 --batches 64 --batch-size 8 --offset 57000 --shared-offset 56000
```

| Operation | Source window | Tenant-scoped opaque targets |
| --- | --- | --- |
| `W-8/disjoint` | Advance by the batch size from `--offset` | New target per assertion |
| `W-8/shared-source` | Repeat the same batch from `--shared-offset` | New target per assertion |
| `W-8/shared-targets` | Advance by the batch size from `--offset` | Reuse one target per position across batches |

Every cell uses its own target values. Each batch reads the indexed source rows in UID order and passes their current revisions to `ExternalReferenceService.attach_many`. The service owns identity claims, endpoint locks and lineage changes. A revision conflict rolls back the batch and is counted separately. Workers make no retry. A smaller pool than the worker count adds client checkout contention.

- `completed`, `conflicts`, `failures`, `deadlocks` and `serialization_failures` count transaction outcomes. Deadlocks and serialization failures are subsets of failures.
- `created`, `existing` and `reactivated` count committed **link assertions**. `created_per_s` divides new assertions by cell wall time, including worker setup.
- `p95_ms` is the nearest-rank 95th percentile of batch time, including transaction setup, commit or rollback. `lock_statement_p95_ms` applies the same statistic to each batch's cumulative time in completed `FOR UPDATE` statements. It includes execution and round trips. It cannot isolate the database's lock wait time.
- `sql_calls` and `lock_statements` are totals across attempted batches for this cell. Each batch contributes to the timing distribution, including conflicted or failed batches.

## Failure handling

Read `result.cells` in the aggregate JSON. Status 0 can include measured revision conflicts. Status 1 means an entire contention cell conflicted. Status 2 reports a setup, execution or instrumentation error. A failed serial group may report only its operation and completed count. Previous commits remain in the database. No command retries, repairs or cleans up the target. Compare conditions with the same starting population and run order, or start from separately provisioned equivalent targets.

