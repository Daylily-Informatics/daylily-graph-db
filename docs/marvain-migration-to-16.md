# Moving an existing Marvain database from TapDB 7 to 16

Use this example when a service shares PostgreSQL with TapDB, holds issued
identifiers and must keep its history. It covers discovery, access preparation
and inventory from a real Aurora PostgreSQL 17.9 installation running
TapDB 7.0.13. The quiesced provider snapshot and logical backup both
succeeded. RDS completed the in-place 17.9 to 18.6 upgrade after a
temporary capacity change. All 24 schema changes, history adoption and
template seeding succeeded in place. See the cutover record below for
application activation and acceptance.

[Marvain source at 4.2.6](https://github.com/Daylily-Informatics/marvain/tree/4.2.6)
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
  --deployer-profile "$DEPLOYER_PROFILE" --execution-role-name "$CFN_ROLE_NAME" --target-version 18.6
```

The provider offered a direct major version change. The database operator
was denied IAM role lookup. This left the role's existence unresolved.
In 4.2.3 the operator reads Aurora and the stack, and a separate personal
deployment profile reads the exact execution role. This returned both the
upgrade path and the role. Give the deployer permission to pass only this
role to CloudFormation. The administrator manages role policies, the
permissions boundary and the assignment. The image builder needs no
database passwords.

#### If CloudFormation rejects the SAM transform

During Marvain’s first deployment, the personal deployer staged the
release successfully. Change set creation then failed with the *execution
role* as the denied principal. The deployer already had permission to use
the transform. The role assumed by CloudFormation also needs it.

For a SAM deployment in Ohio, include this statement in the execution
role's application update policy. Keep the separate stack permission
on the deployer scoped to the stack and execution role. Select the
transform ARN for your deployment region.

```json
{
  "Effect": "Allow",
  "Action": "cloudformation:CreateChangeSet",
  "Resource": "arn:aws:cloudformation:us-east-2:aws:transform/Serverless-2016-10-31"
}
```

This failure happens before the stack update. After the administrator
corrects the policy, retry the same tagged deployment. The existing
database conversion, backup and image artifacts remain valid.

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

The first full-row capture exceeded the default 128 MiB evidence limit.
The ordered audit digest worked for discovery, covering 66 tables,
138,447 rows including 76,130 audit records and 18 sequences. TapDB then
refused compact mode for this source’s exact pending migration set. A
successful inventory alone does not demonstrate migration support.

Select full mode for this case. The operator used a 512 MiB limit for
serialized row evidence. This setting is distinct from the final size of
the receipt on disk. Keep the same evidence mode and limits for all stages
bound to the resulting contract.

The next failure was `Unknown allocator mapping: ay_instance_seq`.
Four unused optional generators had no rows or live template bindings.
The [7.0.13 schema](https://github.com/Daylily-Informatics/daylily-tapdb/blob/7.0.13/schema/tapdb_schema.sql#L10-L13)
declares their exact names and prefixes. The
[packaged binding migration](https://github.com/Daylily-Informatics/daylily-tapdb/blob/16.0.0/schema/migrations/20260910_220000_sequence_prefix_bindings.sql)
also names them. Supply this evidence only when it applies to the source.
Never derive ownership from a name alone or advance an unused generator
to make it appear mapped.

```json
{
  "wx_instance_seq": {"kind":"prefix","prefix":"WX","evidence":"https://github.com/Daylily-Informatics/daylily-tapdb/blob/7.0.13/schema/tapdb_schema.sql#L10"},
  "wsx_instance_seq": {"kind":"prefix","prefix":"WSX","evidence":"https://github.com/Daylily-Informatics/daylily-tapdb/blob/7.0.13/schema/tapdb_schema.sql#L11"},
  "xx_instance_seq": {"kind":"prefix","prefix":"XX","evidence":"https://github.com/Daylily-Informatics/daylily-tapdb/blob/7.0.13/schema/tapdb_schema.sql#L12"},
  "ay_instance_seq": {"kind":"prefix","prefix":"AY","evidence":"https://github.com/Daylily-Informatics/daylily-tapdb/blob/7.0.13/schema/tapdb_schema.sql#L13"}
}
```

Save the reviewed declarations as `MAPPINGS`. The schema command has its
own `--dry-run` option and writes the named receipt. It rejects global
JSON mode. Use the operator’s original external journal.

```bash
tapdb --config "$SOURCE_CONFIG" db-config update \
  --inventory-mode full --inventory-max-receipt-bytes 536870912
tapdb --config "$SOURCE_CONFIG" db schema migrate --dry-run \
  --sequence-mappings "$MAPPINGS" --receipts-dir "$JOURNAL" \
  --receipt "$EVIDENCE/live-preflight.json"
```

This captured 16 pending changes through 10.1.11. Keep the live result
separate from the post-upgrade preflight against the eligible writer.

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

## Close writes and capture the preserved source

The [4.2.4 operator](https://github.com/Daylily-Informatics/marvain/releases/tag/4.2.4)
reads the saved maintenance record. Use an approved window. Save the
original record only once. Replacing it during the outage would lose the
pre-maintenance settings.

```bash
operator=(marvain --json --config "$APP_CONFIG" --env "$ENVIRONMENT"
          --profile "$OPERATOR_PROFILE" --region "$REGION" deployment)
"${operator[@]}" maintenance-traffic --record "$RECORD" --phase close-ingress
"${operator[@]}" migration-backlog
```

The 4,121 published deliveries in this case all had a written result.
The dispatcher stays enabled during drain. Resolve outstanding deliveries
with the original release before stopping consumers. Approximate queue
counts alone cannot establish completion.

```bash
"${operator[@]}" maintenance-traffic --record "$RECORD" --phase pause-consumers
```

Allow outstanding invocations to finish. Preserve the independent journal
and capture a new provider snapshot with the procedure above. The provider
reported the encrypted, quiesced 17.9 snapshot available. Include every
original receipt directory in a recovery family. Use an existing family
unchanged when one exists. The following command starts a new family for a
source with one journal. Supply a new operator-selected UUID as FAMILY_ID.

```bash
tapdb --config "$SOURCE_CONFIG" --json db identity inventory \
  --source-version 7.0.13 --sequence-mappings "$MAPPINGS" \
  --new-recovery-family-id "$FAMILY_ID" --family-receipts-dir "$JOURNAL" \
  --family-receipt "$FAMILY" --receipt "$EVIDENCE/final-contract.json" --receipt-only
tapdb --config "$SOURCE_CONFIG" --json backup create --class full \
  --source-contract "$EVIDENCE/final-contract.json" --recovery-family "$FAMILY" \
  > "$EVIDENCE/native-backup.json"
```

Keep the provider snapshot, logical backup and journal together. The
pre-upgrade source contract belongs to the original catalog. The engine
change can alter how PostgreSQL represents constraints. Never modify or
reuse an earlier live preflight as authorization for the new catalog.

### Two operator issues specific to a shared schema

The source uses a relation named `agent_tokens`. The 16.0.0 backup code
rejected `row_counts.agent_tokens` even though the value was a PostgreSQL
count. The first attempt failed before creating a usable backup.
[Operator change 2cef789](https://github.com/Daylily-Informatics/daylily-tapdb/commit/2cef789)
allows only ordinary relation names with exact nonnegative bigint counts
at that location. Keep the table in the backup. Do not remove manifest
fields, redact away a count or disable the secret filter.

Marvain also has vector columns for embeddings. Identify the installed
extension before closing the native database gate. The
[operator changes at 7ee8ea0](https://github.com/Daylily-Informatics/daylily-tapdb/commit/7ee8ea0)
include a catalog command and recognize Aurora's provider-owned
`vector` 0.8.1 in `public`. This installation also had `pgcrypto` 1.3 and
`plpgsql` 1.0. The extension decision applies to the writer fence only.
Runtime function privileges are a separate binding decision. These two
changes are on the operator branch. The published 16.0.0 distribution
predates them.

```bash
tapdb --config "$SOURCE_CONFIG" --json aurora extensions
```

See the [AWS extension list](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraPostgreSQLReleaseNotes/AuroraPostgreSQL.Extensions.html)
and [pgvector initialization](https://github.com/pgvector/pgvector/blob/v0.8.1/src/vector.c#L40-L51).
Do not drop an extension to make a migration pass.

## Provider maintenance and native migration

### Establish the engine path before stopping service

TapDB 16 requires PostgreSQL 18.6 and an Aurora writer reporting 18.6.2.
The documented comparison covers a 16.13 source. This installation starts
at 17.9. An RDS upgrade option alone does not qualify a TapDB migration.
The TapDB 16 writer fence requires the supported writer build. Do not use
a 17.9 inventory as that fence, falsify the version, or run schema apply to
initialize over history.

The approved route preserves the same cluster. Resolve the 17.9 source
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

### In-place engine change and first schema stage

The approved run then used the existing Aurora cluster and the provider's
default PostgreSQL 18 cluster and instance parameter groups. Substitute the
groups approved for your environment. This is an irreversible engine change.
Do not submit a second request when the first is pending. The operator's
first response described the old version as available. The waiter observes
the requested engine version and its status.

```bash
STARTED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
"${operator[@]}" upgrade-aurora --cluster "$CLUSTER" --version-target 18.6 \
  --cluster-parameter-group default.aurora-postgresql18 \
  --instance-parameter-group default.aurora-postgresql18 --apply
"${operator[@]}" await-upgrade --version-target 18.6 --started-at "$STARTED_AT"
tapdb --config "$SOURCE_CONFIG" aurora version
```

### When the server cannot allocate memory during a major upgrade

The first attempt passed the online prechecks. The source writer then
failed to start inside `pg_upgrade`. The cluster returned to 17.9 with
no pending engine change. The RDS server log reported a request for
6,353,756,160 bytes of shared memory and 5,157,982,208 bytes of system
memory. The cluster event alone did not identify the cause.

[Marvain operator 4.2.6](https://github.com/Daylily-Informatics/marvain/releases/tag/4.2.6)
recognizes the return to the original version and exposes provider events
and writer upgrade errors for the selected stack.

```bash
"${operator[@]}" upgrade-events --started-at "$STARTED_AT"
"${operator[@]}" upgrade-diagnostics --started-at "$STARTED_AT"
```

After approval, keep the old writers stopped. Capture the existing range
before changing it. The example temporarily reserves 8 ACUs on this single
writer because there is no application load to drive automatic scale-up.
Choose a range based on the actual failure and writer configuration.
[Capacity settings](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2.setting-capacity.html)
affect operating cost. Some parameters take effect on reboot.

```bash
"${operator[@]}" aurora-capacity --cluster "$CLUSTER" --min-acu 8 --max-acu 8 \
  > "$EVIDENCE/capacity-plan.json"
"${operator[@]}" aurora-capacity --cluster "$CLUSTER" --min-acu 8 --max-acu 8 --apply
```

Repeat the authorized engine step using a new request start time and
distinct evidence filenames. Restore the recorded range once the engine
attempt has reached a terminal state. This example originally used 0.5–2 ACUs.

```bash
"${operator[@]}" aurora-capacity --cluster "$CLUSTER" --min-acu 0.5 --max-acu 2 --apply
```

The retry completed on the same cluster. RDS returned `available` on
18.6 and accepted restoration to 0.5–2 ACUs. The operator command reported
Aurora writer 18.6.2 on PostgreSQL 18.6. The configured range was
8–8 ACUs for approximately ten minutes. No application traffic was opened.

### Preflight on the upgraded writer

Use the original identity configuration, external journal and recovery
family. A physical identity mismatch requires native recovery. Do not
rewrite the family or edit a preflight receipt. Set a new name for each
stage and keep distinct preflight and application results.

```bash
tapdb --config "$SOURCE_CONFIG" db schema migrate --dry-run \
  --sequence-mappings "$MAPPINGS" --receipts-dir "$JOURNAL" \
  --recovery-family "$FAMILY" --receipt "$EVIDENCE/pre11.plan.json"

# Review the pending closure before applying.
tapdb --config "$SOURCE_CONFIG" --attribution "$MIGRATION_ACTOR" \
  db schema migrate --apply --preflight-receipt "$EVIDENCE/pre11.plan.json" \
  --sequence-mappings "$MAPPINGS" --receipts-dir "$JOURNAL" \
  --recovery-family "$FAMILY" --establish-writer-fence \
  --control-config "$CONTROL_CONFIG" --provider-contract "$PROVIDER_CONTRACT" \
  --receipt "$EVIDENCE/pre11.result.json"
```

### Adopt integrity after reaching the pre-11 boundary

The first 16 migrations committed and the native gate reopened.
The original 7.0.13 source lacked the GVR generator needed by the new
correction receipt. The adoption planner refused to proceed. The
[operator branch at d21a33d](https://github.com/Daylily-Informatics/daylily-tapdb/commit/d21a33d)
provisions absent generators only for the two bundled definitions.
It consults the original recovery history, refuses to recreate a retained
generator, and never issues an identifier during provisioning.
The existing `public` schema requires an explicit owner-selected scope,
with public creation denied. The binding code recognizes the catalog
membership of Aurora's provider-owned `vector` 0.8.1 and `pgcrypto` 1.3
routines with their default invoker privileges. It grants neither
extension to the application. Custom routines remain subject to the
ordinary restrictions.

```bash
tapdb --config "$SOURCE_CONFIG" integrity-adopt provision-prefixes \
  --receipts-dir "$JOURNAL" --recovery-family "$FAMILY" \
  --receipt "$EVIDENCE/prefixes.plan.json"
# Only GVR was missing in this installation.
tapdb --config "$SOURCE_CONFIG" integrity-adopt provision-prefixes \
  --receipts-dir "$JOURNAL" --recovery-family "$FAMILY" \
  --receipt "$EVIDENCE/prefixes.apply.json" --apply
```

Use the same physical operator target for recovery. Supply the target
config for the current template registry claims. In the old registry
Marvain owned XRF and TPX. The current canonical profile reserves them
for TapDB. Never rewrite an issued object's identity to match today's
registry. Select the hosted path explicitly on both plan and apply.
The immutable login scope must be the one the Hub and writer will present.

```bash
tapdb --config "$SOURCE_CONFIG" integrity-adopt plan --seed-config "$TARGET_CONFIG" \
  --hosted-config-identity /tmp/marvain-tapdb.json \
  --receipts-dir "$JOURNAL" --recovery-family "$FAMILY" \
  --output "$EVIDENCE/adoption.plan.json"

# Only after review, with the provider contract selected for this Aurora recovery.
tapdb --config "$SOURCE_CONFIG" integrity-adopt apply --seed-config "$TARGET_CONFIG" \
  --hosted-config-identity /tmp/marvain-tapdb.json \
  --plan "$EVIDENCE/adoption.plan.json" --control-config "$CONTROL_CONFIG" \
  --receipts-dir "$JOURNAL" --provider-contract "$PROVIDER_CONTRACT" \
  --receipt "$EVIDENCE/adoption.result.json" --apply
```

The plan contained 35 original templates, 12,277 instances, 29,228 lineage
rows and 76,130 audit entries. Adoption succeeded with two new definitions
and no existing definitions updated. The new history epoch describes the
state observed at adoption. Older audit events retain their original meaning.

### Complete the remaining tracked schema changes

After the first migration records the native prefix bindings, keep the
same family and journal and start a new plan for the remaining assets.
The historical sequence declarations were needed only for the first
stage in this installation.

```bash
tapdb --config "$SOURCE_CONFIG" db schema migrate --dry-run \
  --receipts-dir "$JOURNAL" --recovery-family "$FAMILY" \
  --receipt "$EVIDENCE/final16.plan.json"

# After reviewing the new plan
tapdb --config "$SOURCE_CONFIG" --attribution "$MIGRATION_ACTOR" \
  db schema migrate --apply --preflight-receipt "$EVIDENCE/final16.plan.json" \
  --receipts-dir "$JOURNAL" --recovery-family "$FAMILY" \
  --establish-writer-fence --control-config "$CONTROL_CONFIG" \
  --provider-contract "$PROVIDER_CONTRACT" --receipt "$EVIDENCE/final16.result.json"
```

The second migration committed eight changes through
`20261213_150000_versioned_meridian_issuance.sql`. The migration runner
completed recovery bookkeeping and released the writer fence. At this
point the database had the target schema, but Marvain still needed new
template definitions, a bound login and conversion of old writer results.

### Convert the application and bind the hosted identity

The immutable columns include category, type, subtype, version, template
UID and lineage endpoints. A conversion manifest cannot approve rewriting
them. [Marvain 4.2.3](https://github.com/Daylily-Informatics/marvain/blob/4.2.3/layers/shared/python/agent_hub/semantic_tapdb.py)
keeps the original 32 MVN definitions and projects those exact coordinates
into the application’s read model. The source contained 4,396 application
objects and 7,881 XRF instances. Of their original edges, 7,878 were
`has_external_reference` and three were `HAS_PROCESSING_EXECUTION`.
Use the persisted links under the original authorization policy. Never
recreate them from a name, a prefix or a copied ID.

Seed the current application and core definitions with the native loader. Current writes use the semantic `marvain` category, the approved
`MVN` allocator and typed identifier service. Existing operational receipts
keep their original command keys. An old completed delivery that is
redelivered must return its committed outcome without issuing another ID.

The [Marvain 4.2.1 operator](https://github.com/Daylily-Informatics/marvain/tree/4.2.1)
adds a read-only plan for this conversion. Using the source operator config,
it matched 4,121 processed writer messages to the exact agent, command key
and previously written result. No result was changed. This command runs
independently of the deployed application images.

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

Use the [TapDB migration operator](https://github.com/Daylily-Informatics/daylily-tapdb/commit/d21a33d)
for both seeding and binding on this installation. It supports an explicitly
selected, operator-owned public schema shared with another application.
Use the hosted identity already selected at adoption. Supply the full
application pack directory as `MARVAIN_TEMPLATES`. The loader also includes
the packaged core definitions. Keep the original definitions and skip
existing coordinates.

The operator config stays on the maintenance host. Its tunnel and TLS
settings select the writer while TapDB binds the actual Linux path
`/tmp/marvain-tapdb.json`. Never ship the operator stanza to Lambda.
Close all runtime sessions first. Review the plan, in particular the
domain, issuer, tenant scope and TEMP revocations, before applying it.

```bash
tapdb --config "$TARGET_CONFIG" --attribution "$MIGRATION_ACTOR" \
  db data seed --config "$MARVAIN_TEMPLATES" --skip-existing \
  --hosted-config-identity /tmp/marvain-tapdb.json

tapdb --config "$TARGET_CONFIG" --json db runtime-principal bind \
  --hosted-config-identity /tmp/marvain-tapdb.json \
  --receipt "$EVIDENCE/runtime16.plan.json"

# After reviewing the exact plan
tapdb --config "$TARGET_CONFIG" --json db runtime-principal bind \
  --hosted-config-identity /tmp/marvain-tapdb.json \
  --receipt "$EVIDENCE/runtime16.plan.json" --apply
```

In the Marvain cutover, seeding inserted 46 definitions, skipped the two
already present and ensured seven prefixes. The bind plan selected domain
`V`, issuer `marvain`, schema `public`, global rows and no tenant. For
this installation, it removes the database TEMPORARY privilege from
PUBLIC and the runtime login. Review that effect on any other applications
sharing your database before applying your own plan.

The reviewed plan applied 32 grants and TapDB reported that the hosted
login could no longer use TEMP. This scope uses the global installation
without a Dot tenant. Select your own installation's explicit tenancy.

After binding, carry the original command results forward using the
application operator. Keep application producers and consumers paused.

```bash
"${operator[@]}" adopt-writer-results --operator-config "$TARGET_CONFIG" \
  --cluster "$CLUSTER" --attribution "$MIGRATION_ACTOR" --apply
```

The Marvain operator committed 4,121 prior results in one transaction.
It added the committed result to each processed message’s metadata,
preserving each original object and its identifier. This completed the
in-place database conversion. No application traffic was open at this point.

Stop the native runner at `runtime_bind` when activation belongs to the
application team. Keep the bind result, migration receipt, operator journals,
service conversion record and deployment record separate. Apply the reviewed
release with matching Hub, writer and responder artifacts. Use the same
LiveKit dispatch name on both ends. Set `RELEASE_CONFIG` to the staged
service configuration for the tagged release, including the two runtime
secret references and image digests. Select the SAM template built for
that release on the designated builder. The deployment profile passes
the approved execution role to CloudFormation.

```bash
marvain --config "$RELEASE_CONFIG" --env "$ENVIRONMENT" \
  --profile "$DEPLOYER_PROFILE" --region "$REGION" deploy --no-guided \
  --prebuilt-template "$BUILT_TEMPLATE" --execution-role-arn "$CFN_ROLE_ARN"
```

On a deployment failure, keep traffic paused and use the change set and
stack events to resolve the first failing resource. A rollback to the
previous application template does not reverse the database migration.
Use the original maintenance record to restore consumers and then ingress
after CloudFormation completes the update.

```bash
"${operator[@]}" maintenance-traffic --record "$RECORD" --phase resume-consumers
"${operator[@]}" maintenance-traffic --record "$RECORD" --phase open-ingress
```

Record deployment and user acceptance
independently. If migration stops, follow the native reconciliation step
for the failed stage. Once the new writer has issued any identifiers,
reconcile those allocations before considering any earlier recovery point.
