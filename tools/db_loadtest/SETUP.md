# Prepare a dedicated TapDB benchmark target

Use Python 3.12 or later with this kit and the TapDB 18.0.0 release in the
same environment. Install TapDB's `aurora` extra if the target uses Aurora.
Use one dedicated, non-production database per comparison or dataset shape.
Population commits real TapDB objects, lineage, and audit history. The kit
never creates, resets, or drops a database.

## Deployment descriptor

All measured commands require `--environment "$ENVIRONMENT"`. Use an absolute
path to a JSON object with public labels. The four required fields are
`runner_provider`, `database_provider`, `database_service` and `placement`.
For a local database on the driver host, for example, supply
`{"runner_provider":"local","database_provider":"local","database_service":"postgresql","placement":"same-host"}`.

For AWS use `aws` as the provider and include region, zone and instance type
for each AWS component. For example, a colocated EC2 and Aurora study could
use these values when they match the deployed resources.

```json
{
  "runner_provider": "aws", "runner_region": "us-east-1", "runner_zone": "us-east-1a",
  "runner_instance_type": "t3.medium", "runner_credit_mode": "unlimited",
  "database_provider": "aws", "database_service": "aurora-postgresql",
  "database_region": "us-east-1", "database_zone": "us-east-1a",
  "database_instance_type": "db.t4g.medium", "database_capacity_mode": "provisioned",
  "database_storage": "aurora", "database_readers": 0, "database_encrypted": true,
  "placement": "same-zone"
}
```

Optional fields include `runner_cpu_model`, `runner_storage`, `database_vcpus`,
`database_ram_mib`, `database_min_acu` and `database_max_acu`. For tuning experiments
use `database_cluster_parameter_group_label` and
`database_instance_parameter_group_label` for public aliases of the selected
cluster and writer parameter groups. Use public
descriptions only. Keep addresses, role and account names, instance IDs,
credentials and raw cloud responses private.

Before timing begins, one runtime session records the server and Aurora
versions, TLS protocol, memory settings, query parallelism, JIT and connection
limit. The session receives any PostgreSQL tuning requested for that experiment.
The kit records
the operating system, kernel, architecture, visible RAM and logical CPU count
on the runner. No cloud discovery permission is needed by the driver.
The report exports one row per run to `environment.csv`. Join the stage
and operation CSVs to that file by `run`. Use the original 1.x driver to
render historical format 1 files.

## 1. Select a native target

Provision the database and schema through TapDB's operator workflow. Keep
the native v4 config, its assigned issuance profile, and its registry inputs
private. Use the same config for seeding, population, and workloads.

| Native setting | How the kit uses it |
| --- | --- |
| `meta.client_id`, `meta.database_name`, `meta.owner_repo_name` | Identify the application, namespace, and owner. |
| `meta.issuance_profile`, domain and prefix registries | Apply the configured identity contract. For Meridian profile v2, retain the assigned site, registry revision, and exact role grants. |
| `target.engine_type`, host, port, database, schema and auth settings | Use TapDB's configured runtime transport and credentials. Keep any Aurora endpoint, signing port, region, profile, and TLS settings in the native target. |
| `target.domain_code`, `target.tenant_id` and claims | Set transaction scope. A primary tenant UUID is required. |
| `target.user` and `target.operator` | Use the separate operator for native provisioning and seeding. Runtime writes identify the configured user as the service subject, the owner as issuer, and the client ID as the service. |
| `safety.safety_tier` | Production is refused. Use a dedicated target even when its tier is shared. |

Apply TapDB's normal runtime principal binding for this database. The
benchmark accepts no separate DSN or administrator override.

For an existing target, use its approved configuration and skip initialization.
For a new local study, the following example uses the same native bootstrap
as the [local example](../../examples/readme/10_bootstrap_local.sh)
and binds an explicit tenant. Supply your own absolute config and registry
paths, assigned profile JSON, owner, primary tenant UUID, role names and
unused local ports. Local PostgreSQL tools must be on your PATH. This example
uses passwordless local authentication on a dedicated instance.

```sh
tapdb --config "$TARGET_CONFIG" db-config init \
  --client-id "$CLIENT_ID" --database-name "$LOGICAL_NAME" \
  --domain-code "$DOMAIN_CODE" --owner-repo-name "$OWNER_REPO_NAME" \
  --domain-registry-path "$DOMAIN_REGISTRY_PATH" \
  --prefix-ownership-registry-path "$PREFIX_REGISTRY_PATH" \
  --issuance-profile-json "$ISSUANCE_PROFILE_JSON" \
  --engine-type local --host localhost --port "$PG_PORT" --ui-port "$UI_PORT" \
  --database "$DATABASE" --schema-name "$SCHEMA_NAME" \
  --user "$RUNTIME_USER" --operator-user "$OPERATOR_USER" \
  --tenant-id "$TENANT_ID" --safety-tier local
tapdb --config "$TARGET_CONFIG" pg init
tapdb --config "$TARGET_CONFIG" pg start-local
tapdb --config "$TARGET_CONFIG" bootstrap local --no-gui
```

The study used `{"version":1,"mode":"canonical"}` with assigned prefixes.
If your profile requires additional governance authorization, supply it
through TapDB's operator process before continuing. Keep the full holder
grant, credentials and any endpoint files private.

Use the existing native **local**, **compose** or **aurora** target when
comparing backends. Do not run local instance setup against a managed
target. For Aurora configure an approved absolute `target.sslrootcert`
path and preserve hostname verification. The first clean CI runner
observed a digest mismatch on the candidate's automatic CA download.
No Aurora performance measurements or qualification are included here.
When switching targets, use a new private state directory and independent
storage. Keep the original client revision and other workload inputs
constant if the backend is the variable under study.

## 2. Generate and seed the pack

Set `TARGET_CONFIG` to the absolute path of the private v4 config and
`PACK_DIR` to a new absolute directory. Set `INSTANCE_PREFIX` to the exact
assigned instance prefix for these templates. For a v2 profile, use the
approved generic role allocation. The pack grants no issuance authority.
A bundled operational prefix such as `GSE` or `TPX` cannot be used for a
client template. The standalone TapDB test registry shipped with 16.0.0
assigns `WEN` to `daylily-tapdb` under the synthetic `Z` namespace. Use it
only for a matching TapDB-owned test deployment with that registry selected.

```sh
python -m tapdb_benchmark templates --path "$PACK_DIR" --prefix "$INSTANCE_PREFIX"
tapdb --config "$TARGET_CONFIG" db data seed -c "$PACK_DIR" --include-workflow
```

Keep the actual generated pack and its matching configuration together.
The five definitions cover series, events, documents, eight-child strips,
and 96-child plates. Generation refuses to overwrite the definitions.

## 3. Populate the study

Use two separate absolute directories. `PRIVATE_STATE` holds the actual
database identifiers and history boundary. `RESULTS` holds aggregate
reports and must be outside both the state and configuration directories.
Set `REVISION` to the client tag or commit that you installed. Set
`SCHEMA_REVISION` to the source revision used to provision this schema.
For a tagged client, add `--release "$RELEASE_RECORD"` with the corresponding
numeric tag and full Git commit in the [release record format](releases/16.0.0.json).
The bundled 16.0.0 record identifies only that historical control.
For development snapshots omit the release option.
Add `--kit-revision` with the full Git commit of the measurement kit when known.

```sh
python -m tapdb_benchmark \
  --config "$TARGET_CONFIG" --environment "$ENVIRONMENT" --state "$PRIVATE_STATE" --out "$RESULTS" \
  --label tiered-1000 --revision "$REVISION" --schema-revision "$SCHEMA_REVISION" \
  --pool 1 \
  populate --shape tiered --size 1000
```

- For **tiered** data, run workloads at the current size, then repeat population with
  a larger size and a new label. The tiers are 1,000, 10,000, 100,000,
  1,000,000, 10,000,000 and 100,000,000. The first two add hubs of degree
  8, 128, 1,024, and 8,192.
  Later growth adds 16-record components with 32 directed links each.
- For **recovery**, use a fresh target and state. Choose `--shape recovery` and
  a positive multiple of 16. The study used 7,904 records and then 7,920.
  This shape consists entirely of the 16-record components. Run the native
  TapDB backup commands against this target. W-1 through W-8 require the
  tiered index and reject recovery state even when the record counts match.

Each record carries a 1 KiB payload. Both shapes contain two business links
per record on average. The loader uses one writer unless you specify
`populate --population-workers N` with enough pool slots. This option
parallelizes independent tiered components beyond 10,000 records. Each
worker owns its transaction. A single writer publishes the private index
in deterministic selector order. The measured client maps the same
read-only index at every size with one 8-byte offset per record. Allow local space for
the old index, the new rows and their replacement file during population.
Keep setup time separate from workload timing.

Population replaces the private index only after all batches commit and a
fresh history boundary is captured. Use the exact current size for workloads.
Keep the config path stable and reserve the state for this database's
lifetime. Replacing a database behind the same endpoint requires new state.

If population stops with a pending marker, earlier batches may already be
committed. Keep that state for diagnosis. Use a fresh dedicated target and
state for a clean restart. The kit never retries or removes committed data.

## Compare growth writers

The default writer creates one object or link at a time. With TapDB 17,
`populate --bulk-growth` selects [native batch creation](../../docs/bulk-creation.md)
for the regular 16-object components. Both writers use one transaction per
160 objects and 320 links, or the remaining whole components at the tail.
The two initial tiered populations through 10,000 keep their hub layout
and original writer. Both growth flags require a larger tier or the
recovery shape. No benchmark runs automatically.

For a comparison, start with two equivalent, dedicated 10,000-object
targets. Run one command per target using the [README helper](README.md),
switching the configuration, deployment descriptor and private state between
them. Hold the client version, schema, worker count, pool, hardware and
database configuration fixed.

```sh
run_tapdb_benchmark ordinary-growth 8 populate --shape tiered --size 100000 \
  --population-workers 8 --population-timing
# Select the independent second target and its private state before continuing.
run_tapdb_benchmark bulk-growth 8 populate --shape tiered --size 100000 \
  --population-workers 8 --population-timing --bulk-growth
```

The aggregate records both flags. With `--population-timing`,
`result.growth_intervals` reports net additions and wall throughput in
objects/s, at the first complete worker group after each 10,000 additions
and at each tier end. Per-batch summaries include mean, p50, p95 and p99
for transaction time, SQL execution, flushes, connection reservation and
commit. Durations are in milliseconds and call counts are per transaction.
Group wait measures the coordinator from last submission to all results
ready. It overlaps worker activity and is absent for a single writer. Phase
totals can overlap too. Database-side audit and ID issuance are included
in native statement times. These client measurements cannot isolate
individual trigger costs. Tracing adds overhead, so use separate untraced
runs for headline throughput. Keep the framework, flags and target versions
with each report. No object values, selectors or raw trace events are added
to the aggregate.

## Population windows

With `--population-timing`, each completed growth interval records UTC start
and end, client process CPU seconds, commits, driver retries, object and link
additions, and summed worker flush and commit milliseconds. These totals and
the per-batch percentiles come from observed native spans. Workers can overlap.
The driver does not retry failed batches. The zero retry count describes
the driver only. Failures still stop the load and retain the pending marker.
`allocation_ms` is null because server-side issuance runs inside the flush
and has no separate client timing span.

Add `--population-telemetry postgres` to a timed load to use the same extra
observer connection and PostgreSQL waits, I/O and WAL measurements as the
request driver. Statistics snapshots bracket the timed interval. Database
counters may include unrelated work. Compare the same telemetry settings.
The report exports these intervals to `population.csv`, separate from
request windows. Join each interval to its complete configuration via the
run ID. Use `--revision`, `--kit-revision` and `--schema-revision` to retain
client, measurement and schema identities.

To measure write impact, compare corresponding object ranges on dedicated
targets with different declared index configurations. Keep writer count,
bulk mode and pool fixed. Compare objects/s, commit and flush latency,
index bytes from the [read diagnostic](READS.md#jsonb-and-bounded-lineage)
and recorded index build time. No measurement command installs an index.
