# Prepare a dedicated TapDB benchmark target

Use Python 3.12 or later with this kit and the TapDB 15.0.1 release in the
same environment. Install TapDB's `aurora` extra if the target uses Aurora.
Use one dedicated, non-production database per comparison or dataset shape.
Population commits real TapDB objects, lineage, and audit history. The kit
never creates, resets, or drops a database.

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
as the [local example](https://github.com/Daylily-Informatics/daylily-tapdb/blob/15.0.1/examples/readme/10_bootstrap_local.sh)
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
Set `REVISION` to the client tag or commit that you installed.

```sh
python -m tapdb_benchmark \
  --config "$TARGET_CONFIG" --state "$PRIVATE_STATE" --out "$RESULTS" \
  --label tiered-1000 --revision "$REVISION" --pool 1 \
  populate --shape tiered --size 1000
```

- For **tiered** data, run workloads at the current size, then repeat population with
  a larger size and a new label. The tiers are 1,000, 10,000, 100,000, and
  1,000,000. The first two add hubs of degree 8, 128, 1,024, and 8,192.
  Later growth adds 16-record components with 32 directed links each.
- For **recovery**, use a fresh target and state. Choose `--shape recovery` and
  a positive multiple of 16. The study used 7,904 records and then 7,920.
  This shape consists entirely of the 16-record components. Run the native
  TapDB backup commands against this target. W-1 through W-8 require the
  tiered index and reject recovery state even when the record counts match.

Each record carries a 1 KiB payload. Both shapes contain two business links
per record on average. The portable loader uses one writer, including when
the pool permits more connections. The original study used parallel writers
for growth, so compare workload timings separately from setup duration.

Population replaces the private index only after all batches commit and a
fresh history boundary is captured. Use the exact current size for workloads.
Keep the config path stable and reserve the state for this database's
lifetime. Replacing a database behind the same endpoint requires new state.

If population stops with a pending marker, earlier batches may already be
committed. Keep that state for diagnosis. Use a fresh dedicated target and
state for a clean restart. The kit never retries or removes committed data.
