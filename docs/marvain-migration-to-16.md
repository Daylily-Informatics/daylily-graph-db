# Moving an existing Marvain database from TapDB 7 to 16

Use this example when a service shares PostgreSQL with TapDB, holds issued
identifiers and must keep its history. It covers discovery, access preparation
and inventory from a real Aurora PostgreSQL 17.9 installation running
TapDB 7.0.13. The engine change, historical conversion, runtime binding and
application cutover below are **pending**. The inventory was taken while the
source could still change. It is not a backup or a final writer fence.

[Marvain source at 4.2.0](https://github.com/Daylily-Informatics/marvain/tree/4.2.0)
contains the service commands and writer changes. See the
[16.0.0 release notes](tapdb-16-release-notes.md) and
[operator migration contract](operator-migrations.md) for the native operations.

```mermaid
flowchart TD
    S[Running service and original registries] --> I[Live inventory and ownership]
    I --> P[Prepare logins and operator tools]
    P --> M{Supported maintenance path approved?}
    M -->|No| H[Keep current writer and service]
    M -->|Yes| Q[Quiesce producers and drain existing work]
    Q --> B[Source recovery point and external journals]
    B --> E[Provider maintenance on the preserved cluster]
    E --> F[TapDB native fence and backup on eligible writer]
    F --> A[Tracked migration and pre-11 adoption]
    A --> D[Application conversion and runtime binding]
    D --> R[Deploy Hub, writer and responder together]
```

## What worked before maintenance

### 1. Identify the real source

Use the deployed service version and package pin. A newer Git tag or an
image in a registry is not evidence of the running version. Preserve the
original client ID, logical database, physical database, schema, owner repo,
domain and prefix registries, issuance profile, external references, runtime
configuration and operator attribution. In Marvain the production application
was 4.0.23. Extract the registry files from the source tag for that deployment.
Do not substitute the new template pack or infer issuance from identifier text.

Use an explicit personal operator profile and dedicated credentials. In the
examples, supply all shell variables from the selected installation. Paths
must be absolute, private, unique for the attempt and available to the executing
host. Keep passwords, media, user records, inventories, provider details and
recovery receipts out of Git. These commands are independent steps. Review
the output and resolve each failure before continuing.

```bash
marvain --json --config "$APP_CONFIG" --env "$ENVIRONMENT" \
  --profile "$OPERATOR_PROFILE" --region "$REGION" deployment migration-inputs \
  --execution-role-name "$CFN_ROLE_NAME" --target-version 18.6
```

The provider offered a direct major version change. The selected operator
could read the database and could not read the requested IAM role. An IAM
denial does not establish whether the role exists. Keep deployment delegation
with the administrator. The image builder needs no database passwords.

### 2. Bootstrap the two login identities

Create each missing secret once. Marvain takes the password from Secrets
Manager's generator. Capture only the returned ARN and username. Do not
recreate or rotate an existing secret on a repeat build.

```bash
marvain --json --config "$APP_CONFIG" --env "$ENVIRONMENT" \
  --profile "$OPERATOR_PROFILE" --region "$REGION" deployment create-database-secret \
  --purpose tapdb --username marvain_tapdb_runtime

marvain --json --config "$APP_CONFIG" --env "$ENVIRONMENT" \
  --profile "$OPERATOR_PROFILE" --region "$REGION" deployment create-database-secret \
  --purpose operational --username marvain_operational
```

Keep three independent configs. The source inventory uses the original
registries. The other two describe one new login each. Select the actual
operator and runtime secret ARNs independently. This example shows the
source inventory connection through a private tunnel. The hostname must
remain the certificate name. The loopback address and local port are only
the transport. Use the actual server port for the provider identity.
The domain and profile below belong to this source.

```bash
umask 077
tapdb --config "$SOURCE_CONFIG" db-config init \
  --client-id marvain --database-name agenthub --owner-repo-name marvain \
  --issuance-profile-json '{"version":1,"mode":"canonical"}' --domain-code V \
  --domain-registry-path "$SOURCE_DOMAINS" --prefix-ownership-registry-path "$SOURCE_PREFIXES" \
  --engine-type aurora --host "$WRITER_HOST" --region "$REGION" \
  --aws-profile "$OPERATOR_PROFILE" --cluster-identifier "$CLUSTER" \
  --hostaddr 127.0.0.1 --port "$LOCAL_PORT" --server-port 5432 --ui-port 8911 \
  --database agenthub --schema-name public --ssl verify-full --sslrootcert "$RDS_CA" \
  --user marvain_tapdb_runtime --secret-arn "$TAPDB_SECRET" --no-iam-auth \
  --operator-user agenthub --operator-secret-arn "$OWNER_SECRET" --no-operator-iam-auth \
  --allow-global-claims --safety-tier production --destructive-operations blocked
```

For the new configs use the approved target registries and the respective
user and secret. Select `--no-allow-global-claims` for the operational login.
Keep operator settings off the deployed runtime. For each login, first plan
and review, then apply the bootstrap with the same config.

```bash
tapdb --config "$LOGIN_CONFIG" --json db runtime-principal bootstrap > "$PLAN"
tapdb --config "$LOGIN_CONFIG" --json db runtime-principal bootstrap --apply > "$RESULT"
```

Both logins received database CONNECT. The application subsequently applied
its own operational grants. This step requires the existing Marvain tables.

```bash
marvain --json --config "$APP_CONFIG" --env "$ENVIRONMENT" \
  --profile "$OPERATOR_PROFILE" --region "$REGION" deployment grant-operational-access
```

| Identity | Responsibility |
| --- | --- |
| Database owner | Operator-only changes, inventory, backup and migration |
| Operational login | Marvain sessions, queues, operational tables and projections |
| TapDB runtime | Native scope and managed objects after binding |
| Dot, if enabled | Separate tenant-bound principal and transport credential |

Grant neither all tables in the schema nor future tables. The TapDB binder
rejects access to unmanaged service objects. Marvain uses a separate
operational transaction. The writer records the returned identifier on the
native inbox message in the canonical transaction. If the projection fails,
redelivery reuses the receipt. Typed external references and lineage still
own relationships.

### 3. Resolve the exact-owner refusal

The operator received a generic inventory error. The native census and
provider log identified the cause.

```bash
tapdb --config "$SOURCE_CONFIG" --json db census --database agenthub \
  --receipt "$EVIDENCE/operator-census.json"
marvain --json --config "$APP_CONFIG" --env "$ENVIRONMENT" \
  --profile "$OPERATOR_PROFILE" --region "$REGION" deployment inventory-failures \
  --since-minutes "$INCIDENT_WINDOW_MINUTES"
```

Here the database belonged to `agenthub`, the schema to `pg_database_owner`,
and no tables had RLS enabled. PostgreSQL makes the database owner an implicit
member of that role. TapDB required an exact owner match. Under the approved
database owner, Marvain aligned only the shared schema.

```bash
marvain --json --config "$APP_CONFIG" --env "$ENVIRONMENT" \
  --profile "$OPERATOR_PROFILE" --region "$REGION" deployment align-public-owner
```

The command preserves explicit third-party ownership by refusing the change.
It leaves table owners and security policies intact. If the census reports a
different ownership or row-security problem, resolve that specific issue with
the database administrator. Do not run owner changes at application startup.

### 4. Capture the bounded source contract

The first full-row capture exceeded the 128 MiB native evidence limit in the
audit log. Select the supported ordered audit digest and retain that choice
for the migration. This still covers every audit row. It does not replace a
full backup of the row contents.

```bash
tapdb --config "$SOURCE_CONFIG" db-config update \
  --inventory-mode audit_log_ordered_digest/v1
tapdb --config "$SOURCE_CONFIG" --json db identity inventory \
  --source-version 7.0.13 --receipt "$EVIDENCE/source-contract.json" --receipt-only
```

The resulting source contract covered 66 tables, 138,447 rows including
76,130 audit records, and 18 sequences. The service was still live. The
receipt used 132,742,669 evidence bytes, close to the existing limit.
If later growth exceeds native capacity, stop on that error and resolve the
supported capture method with TapDB. Do not omit history or raise the limit
as part of an application deploy.

### 5. Prepare provider recovery while the application is running

The [Marvain 4.2.2 operator](https://github.com/Daylily-Informatics/marvain/releases/tag/4.2.2)
records the source and restart settings without pausing service. The source
in this example had one encrypted writer, one day of automated retention,
four enabled schedules, five active event mappings and one responder.
Use the actual receipt for your installation. A missing concurrency
reservation means unreserved. A zero reservation prevents invocation.

```bash
umask 077
marvain --json --config "$APP_CONFIG" --env "$ENVIRONMENT" \
  --profile "$OPERATOR_PROFILE" --region "$REGION" deployment maintenance-inputs \
  > "$EVIDENCE/maintenance-inputs.json"
tapdb --config "$SOURCE_CONFIG" db-config update \
  --backup-storage-uri "$STORAGE_URI" --backup-receipts-directory "$JOURNAL"
```

Use an existing private canonical journal directory. The explicit storage
URI must contain no credentials. In the source config, set
`backup.provider_snapshots.enabled` to true and
`backup.provider_snapshots.cluster_identifier` to the source cluster.
Use the selected AWS profile and region for the provider SDK too.

```bash
export AWS_CONFIG_FILE="$OPERATOR_AWS_CONFIG"
export AWS_PROFILE="$OPERATOR_PROFILE"
export AWS_REGION="$REGION"
tapdb --config "$SOURCE_CONFIG" --json backup create --class provider-snapshot \
  --note "Pre-maintenance recovery point with active writers" \
  > "$EVIDENCE/provider-create.json"
```

Pass the returned `manifest.content_inventory.snapshot_identifier` as
`SNAPSHOT_ID` to the asynchronous RDS waiter.

```bash
marvain --json --config "$APP_CONFIG" --env "$ENVIRONMENT" \
  --profile "$OPERATOR_PROFILE" --region "$REGION" deployment await-snapshot \
  --snapshot "$SNAPSHOT_ID" > "$EVIDENCE/provider-state.json"
```

RDS returned available for the encrypted 17.9 snapshot. It captures the
cluster at that point. Writes after that instant require a later recovery
point. Restore creates a separate cluster, so retain the original connection
and authorization information and keep both writers closed during recovery.
See [Aurora backup and restore](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.Managing.Backups.html).

## What still requires an approved maintenance window

### Establish the engine path before stopping service

TapDB 16 requires PostgreSQL 18.6 and an Aurora writer reporting 18.6.2.
The documented comparison covers a 16.13 source. This installation starts
at 17.9. An RDS upgrade option alone does not qualify a TapDB migration.
The TapDB 16 writer fence requires the supported writer build. Do not use
a 17.9 inventory as that fence, falsify the version, or run schema apply to
initialize over history.

The proposed route preserves the same cluster. Resolve the 17.9 source
recovery and allocation controls with the provider and TapDB owner first.
Use the [Aurora major upgrade procedure](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/USER_UpgradeDBInstance.PostgreSQL.MajorVersion.html)
for the selected writer, parameter group and extensions. If a new cluster
is required instead, use native fenced recovery with its original journals.
A historical copy must never be promoted. Stop if the source cannot be
protected under the selected route.

1. Select the complete [operator environment](operator-migrations.md),
   including PostgreSQL 18.6 clients, private connectivity, attribution and
   the original external journal locations. Keep builder, deployer, database
   operator and runtime identities separate. Obtain explicit maintenance and
   recovery authority.
2. Quiesce ingress and scheduling. Drain outstanding writes using the old
   release, then stop remaining consumers, workers and database pools.
   Preserve upload state, undelivered messages and retry identities. Secure
   the compatible source recovery point, provider snapshot, final source
   contract and allocator evidence before any engine change. Keep writers
   closed throughout. A provider snapshot alone cannot authorize issuance.
3. Perform only the approved provider maintenance. Use
   `tapdb --config "$TARGET_CONFIG" aurora version` on the operator host.
   Keep the service offline on an unsupported build. On the eligible
   writer establish the native controls, backup, independent journals and
   exact recovery family required by [service readiness](service-readiness.md).
   Keep the pre-upgrade recovery point separate.
4. Use the receipt-driven `preserved` path. Prepare the stage definition
   before downtime. A pre-11 database may stop at the packaged 10.1.11
   boundary. Review that result, then plan and apply integrity adoption
   with the original family and journal. Resume tracked schema migration
   with the resulting evidence. Do not skip the adoption step by replaying
   SQL or editing the migration tracker.

```bash
tapdb --config "$TARGET_CONFIG" integrity-adopt plan \
  --receipts-dir "$JOURNAL" --recovery-family "$FAMILY" \
  --output "$EVIDENCE/adoption.plan.json"

# Only after review, with the provider contract selected for this Aurora recovery.
tapdb --config "$TARGET_CONFIG" integrity-adopt apply \
  --plan "$EVIDENCE/adoption.plan.json" --control-config "$CONTROL_CONFIG" \
  --receipts-dir "$JOURNAL" --provider-contract "$PROVIDER_CONTRACT" \
  --receipt "$EVIDENCE/adoption.result.json" --apply
```

### Convert the application and bind the hosted identity

Keep existing keys, prefix ownership, audit entries, external mappings and
lineage intact. Review the service conversion from historical template
coordinates to the `marvain` category, with typed external-reference objects
and lineage. Never derive a new identifier from a historical prefix. Existing
processed inbox messages that may be redelivered need an explicit conversion
of their committed results through the owning ORM.

The [Marvain 4.2.1 operator](https://github.com/Daylily-Informatics/marvain/tree/4.2.1)
adds a read-only plan for this conversion. Using the source operator config,
it matched 4,121 processed writer messages to the exact agent, command key
and previously written result. No result was changed. This command runs
independently of the 4.2.0 application images.

```bash
marvain --json --config "$APP_CONFIG" --env "$ENVIRONMENT" \
  --profile "$OPERATOR_PROFILE" --region "$REGION" deployment adopt-writer-results \
  --operator-config "$SOURCE_CONFIG" --cluster "$CLUSTER" --attribution "$PLAN_ACTOR"
```

During approved maintenance, select the preserved target operator config,
the same cluster and the attribution for the write. Add `--apply` only at
the service conversion step. The command preserves previously adopted
results, rejects missing or conflicting projections and commits all changes
in one operator transaction. It does not migrate template coordinates,
issue keys or create relationships.

Use the Linux hosted config identity for runtime binding. In Marvain, the
Hub and writer resolve `/tmp/marvain-tapdb.json`. Stage a protected operator
config at that exact path on an isolated operator host, using the real
writer endpoint and server port. Do not bind to a workstation tunnel path
or ship the operator stanza to Lambda. Close all sessions for the selected
runtime before applying its plan. A refusal concerning unmanaged objects,
routine privileges or tenant scope needs an explicit owner resolution.

```bash
tapdb --config /tmp/marvain-tapdb.json db runtime-principal bind \
  --receipt "$EVIDENCE/runtime-bind.plan.json"

# Use the unchanged plan after review.
tapdb --config /tmp/marvain-tapdb.json db runtime-principal bind \
  --receipt "$EVIDENCE/runtime-bind.plan.json" --apply
```

Stop the native runner at `runtime_bind` when activation belongs to the
application team. Keep the bind result, migration receipt, operator journals,
service conversion record and deployment record separate. Apply the reviewed
release with matching Hub, writer and responder artifacts. Use the same
LiveKit dispatch name on both ends. Record deployment and user acceptance
independently. If migration stops, follow the native reconciliation step
for the failed stage. Once the new writer has issued any identifiers,
reconcile those allocations before considering any earlier recovery point.
