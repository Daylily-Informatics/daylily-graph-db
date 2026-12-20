# Runtime and CLI

This guide lives in the `daylily-tapdb` repository. The Python import package is `daylily_tapdb`.

This document describes how TAPDB is operated today: config-first, namespace-scoped, and CLI-driven. It is intentionally about the substrate layer, not about any one application domain.

## Operating Model

TAPDB treats a runtime as one explicit resolved target made from
`client_id`, `database_name`, `schema_name`, and the physical database
connection fields in a single config file.

The CLI resolves that namespace from config metadata and explicit runtime flags:

```bash
tapdb --config /abs/path/to/tapdb-config.yaml ...
```

The config file must carry `meta.client_id` and `meta.database_name`. The runtime context helpers live in [`daylily_tapdb/cli/context.py`](../daylily_tapdb/cli/context.py), and the public command groups are defined in [`daylily_tapdb/cli/__init__.py`](../daylily_tapdb/cli/__init__.py).

Config initialization requires `--config` and writes the single target that later runtime commands use directly.

### Check the configured EUID format

`tapdb --config "$TARGET_CONFIG" info --json` reports the Meridian library
version separately from `meridian.configured_issuance`. Schema migration
reports the selected profile and warns when future issuance remains historical.
For a format-changing apply review [the acceptance procedure](identity-and-scoping.md#review-an-euid-format-change).

### Runtime read settings

Use [scoped timing](debug-timing.md) to distinguish pre-ping, transaction
setup and query time. Use [query windows](query-windows.md) for explicit
operation-specific bounds. No runtime-wide lookback is applied.

Merge the following optional fields into the existing v4 `target` mapping.
Keep the target's connection, identity and authorization fields in place.
These numbers illustrate allocation and carry no throughput recommendation.

```yaml
target:
  execution:
    processes: 2
    workers: 6
    total_pool_size: 5
  postgresql_tuning:
    work_mem_kb: 2048
    max_parallel_workers_per_gather: 0
  query_cache_size: 500
```

For a Python runtime, pass `**runtime_options(cfg)` from
`daylily_tapdb.performance` to `TAPDBConnection` with the resolved target, as
shown in the [Python example](../README.md#python-api). To choose settings
in Python instead, pass `execution=ExecutionConfig(processes=2, workers=6,
total_pool_size=5)`, `tuning=PostgreSQLTuning(work_mem_kb=2048,
max_parallel_workers_per_gather=0)` and `query_cache_size=500`. Both classes
are exported by `daylily_tapdb`. Keep execution and workload tuning on the
runtime principal. The web and admin pools use the tuning and cache settings
and retain their own pool sizes.

#### How the caller shares its pool

| Setting | Meaning |
| --- | --- |
| `execution.total_pool_size` | Positive total of regular pool slots across the caller and children. Omit to use the constructor's `pool_size` (default 5). |
| `execution.workers` | Positive maximum number of simultaneous independent reads across those processes. Defaults to the total regular pool size. Extra workers can wait for connections. |
| `execution.processes` | Includes the caller. `auto` takes the smallest of available CPUs, workers and regular pool slots. An explicit positive count must fit both workers and pool slots. Use 1 to stay in the caller. |

The constructor's `max_overflow` is a separate, finite allowance shared
across processes. Its default is 10. Set it to 0 for a fixed total.
TapDB divides slots, overflow and workers separately, distributing each
remainder from the caller onward. With the YAML above and `max_overflow=0`,
the caller has three pool slots and the child has two. Each handles up to
three independent reads. Ordinary sessions also use the caller's slots.

With no explicit execution settings, session-only use keeps the original
pool. The first `read_object` resolves automatic sizing. A split across
processes requires an idle pool at that point. Supply `execution` when
constructing the connection if ordinary sessions might already be active.
Then the shares apply immediately. Child processes start on demand as
calls overlap. Inspect `connection.execution_metadata` for the allocation.

Use a guarded Python entry point with the default `spawn` start method.
Applications can pass a `forkserver` context through `mp_context` where
available. Create a connection in the owning process and close it after
the callers finish. Open a new one if the configured principal or scope
changes.

#### Connection defaults and transaction overrides

`work_mem_kb` takes an integer of at least 64 KiB per eligible operation.
`max_parallel_workers_per_gather` takes a nonnegative integer. Zero disables
parallel workers for a gather. PostgreSQL applies these settings to each
new physical connection, including replacements. Omitted settings retain
the server's defaults. `query_cache_size` controls SQLAlchemy's compiled
SQL cache per engine. Zero disables it. Omission keeps the engine default.
The cache stores no query results.

The following function takes an open runtime connection and a persisted
instance EUID. The first read uses the current session. The second can
observe a later commit. Each override applies only to the named setting
and expires on commit or rollback, including rollback after an exception.

```python
from daylily_tapdb import PostgreSQLTuning
from daylily_tapdb.services.object_operations import ObjectSelector, get_object


def read_twice(connection, instance_euid):
    selector = ObjectSelector(record_type="instance", euid=instance_euid)
    with connection.session_scope(tuning=PostgreSQLTuning(work_mem_kb=8192)) as session:
        current = get_object(session, selector)
    independent = connection.read_object(
        selector, tuning=PostgreSQLTuning(max_parallel_workers_per_gather=1)
    )
    return current, independent
```

Use `get_object` for reads that depend on uncommitted writes. The CLI's
`objects get` also uses a scoped session. A single `read_object` call is
synchronous and returns one plain payload.

### Aurora web runtime certificates

The canonical GUI, embedded management APIs (including saved queries and DAG
views), DAG router, and admin pool require `target.sslrootcert` to name an
existing absolute CA bundle file inside the runtime environment. These pools
pass that exact file to libpq with `sslmode=verify-full`. They do not download a
replacement certificate or use a home-directory cache. A missing, relative, or
unavailable configured file fails explicitly; changing `HOME`, file permissions,
or credentials is not a substitute for configuring and mounting the certificate.

### Namespace Layout

The current runtime layout is rooted under:

```text
~/.config/tapdb/<client-id>/<database-name>/
```

The runtime tree is nested beneath `runtime/`:

```text
~/.config/tapdb/<client-id>/<database-name>/runtime/
```

Important subpaths used by the CLI:

- `ui/` for UI PID, logs, and certs
- `postgres/` for local Postgres state
- `locks/` for local lock metadata

For most namespaces the local Postgres socket directory lives under
`runtime/postgres/run/`. When the full path would exceed PostgreSQL's Unix socket
path limit, TAPDB automatically falls back to a short deterministic temp
directory so the local bootstrap path remains runnable from deep worktrees or
temporary test paths.

The namespace model is tested indirectly through the CLI and integration suite, and the canonical config example lives in [`config/tapdb-config-example.yaml`](../config/tapdb-config-example.yaml).

## Command Groups

The root command is `tapdb`. The current help surface shows these top-level groups:

- `version`
- `info`
- `config`
- `bootstrap`
- `ui`
- `db`
- `templates`
- `objects`
- `service`
- `history`
- `references`
- `integrity-adopt`
- `repair`
- `validation`
- `backup`
- `pg`
- `users`
- `cognito`
- `aurora`

That split is deliberate:

- `db-config init` creates the explicit-target TAPDB config; `config` provides
  generic config-file operations.
- `pg` manages local or system PostgreSQL processes.
- `db` manages database lifecycle, schema, migrations, and data seeding.
- `db identity` captures and verifies catalog-complete physical identity/source
  evidence.
- `db sequences` plans, applies, verifies, and reconciles fenced allocator
  changes with external receipts.
- `db runtime-principal` separates offline/CONNECT-only principal preparation
  from receipt-bound schema and immutable-scope binding.
- `templates` exports, validates/imports, and inventories one explicit
  repository-owned template pack.
- `objects` provides governed search, exact lookup, graph traversal,
  narrow updates, lineage writes, repair and soft deletion. See the
  [local and federated search contracts](combined-search.md).
- `service` calls [authenticated service APIs](service-cli.md) for saved
  queries, DAG views and runtime templates. The host controls access.
- `history` captures local boundaries and supports scoped reads and
  reviewed forward corrections. `references` manages typed external
  assertions. `integrity-adopt` supports explicit adoption of history.
- `validation` assesses evidence. `repair` records evidence about an
  existing object.
- `backup` is the backup and recovery lifecycle: `plan`, `create`, `verify`,
  `list`, `restore-plan`, `restore`, `rehearse`. See
  [`docs/backup-and-recovery.md`](backup-and-recovery.md). The older
  `tapdb db data backup`/`restore` commands are deprecated in favour of this
  group.
- `ui` manages the canonical TapDB GUI server process.
- `bootstrap` is the one-command orchestration path.
- `users` manages actor-backed TAPDB auth users.
- `cognito` runs Daycog 4.1.0 or later with the flat config selected by
  `target.cognito_auth_config_path`. Install `daylily-tapdb[cli]` to use
  [Cognito administration](daycog.md) without installing the GUI.
- `aurora` is optional cloud infrastructure support.

Existing-service recovery and conversion must follow the ordered operator
contract in [`docs/service-readiness.md`](service-readiness.md). The service
owns its dependency pin, domain conversion, runtime files, deployment, and
acceptance; TapDB does not infer or perform those steps.

## Local Lifecycle

The basic local flow is:

1. Create or update the explicit target config.
2. Initialize a local Postgres data directory.
3. Start the local Postgres instance.
4. Apply schema.
5. Seed built-in templates and any client packs.
6. Optionally start the canonical TapDB GUI.

The CLI surfaces for that flow are already present and exercised in tests:

```bash
tapdb --config <path> db-config init \
  --client-id <client-id> \
  --database-name <database-name> \
  --owner-repo-name <repo-name> \
  --issuance-profile-json '{"version":1,"mode":"canonical"}' \
  --domain-code <domain-code> \
  --domain-registry-path /abs/path/to/domain_code_registry.json \
  --prefix-ownership-registry-path /abs/path/to/prefix_ownership_registry.json \
  --engine-type local \
  --host localhost \
  --port 5533 \
  --ui-port 8911 \
  --user tapdb_runtime \
  --operator-user tapdb_operator \
  --database tapdb_<client-id>_<database-name> \
  --schema-name tapdb_<client-id>_<database-name>

tapdb --config <path> pg init
tapdb --config <path> pg start-local
tapdb --config <path> db create
tapdb --config <path> db config validate
tapdb --config <path> db schema apply
tapdb --config <path> db data seed
tapdb --config <path> bootstrap local --no-gui
```

`tapdb bootstrap local` is the preferred orchestration entrypoint for local developer setup. It includes optional flags for `--no-gui`, `--include-workflow`, and `--insecure-dev-defaults` for local-only bootstrap flows. The command is documented by the CLI help and covered by the CLI test suite in [`tests/test_cli.py`](../tests/test_cli.py) and [`tests/test_cli_coverage.py`](../tests/test_cli_coverage.py).

Local initialization creates the cluster as the configured operator, keeps the
database and schema operator-owned, and creates the runtime login as
`NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION`. The operator
must be distinct from `target.user`. A runtime binding names the primary
`target.tenant_id` and any explicitly authorized `target.additional_tenant_ids`.
An omitted primary tenant never grants access to every tenant. Global rows
require the separate `target.allow_global_claims` permission on the bound
principal. A session setting cannot expand that permission.

### Runtime DDL boundary

The bound runtime role is a data-plane principal, not a migration principal.
Schema apply and receipt-bound migration revoke `CREATE` on the managed TapDB
schema from `PUBLIC` and the configured runtime role, then verify it is absent.
Normal table and sequence DML grants are unchanged.

This boundary means `CREATE TABLE IF NOT EXISTS` is not a valid startup, read,
or write path. A missing consumer table is a provisioning error. Create or
alter consumer-owned tables only through an explicit migration using a
separate migration role, then grant the runtime role only the DML it needs.
Never put the operator credential in an application process.

For local single-repo runs, TAPDB also ships packaged example registry fixtures
under [`daylily_tapdb/etc`](../daylily_tapdb/etc). They are useful for docs
examples, tests, and isolated TapDB-only bootstrap flows.

This example uses the historical canonical issuance policy explicitly.
TapDB 17 and 18 pin `meridian-euid==2.1.0`. The new Base23 contract has
specification version `2.0.0`. A package install does not change the active
issuer. See [Upgrading to TapDB 15](upgrading-to-15.md) for the policy inputs,
registry revision, role assignments and the reviewed transition.

The package references [Meridian Registry 0.3.2](governance-authorization.md).
The `0.1.1` shown by the GUI describes the public index format. TapDB consumes
the selected local policy and assigned grants.
Keep owner, access, tenant and deployment identity explicit in configuration.
A prefix never selects an actor, database or service.

### Schema and Seed Flow

Schema work is separated from data seeding:

- `tapdb db schema apply` applies the SQL schema.
- `tapdb db config validate` checks namespace config and template-pack structure without touching the database.
- `tapdb db schema migrate` runs tracked SQL migrations.
- `tapdb db data seed` loads templates into the database.

`tapdb db schema apply` returns nonzero when operator preflight, required assets,
schema execution, prefix synchronization, or migration baselining fails. Its
failure exits use the native CLI's `SystemExit` pattern so the command runner
preserves that result; a printed failure is not converted to exit code zero.

That separation matters because TAPDB uses the database as the runtime source of truth for templates, while JSON packs are just input material for seeding and validation. The schema and seed commands are part of the CLI contract and are exercised against a real ephemeral PostgreSQL instance in [`tests/test_pg_integration.py`](../tests/test_pg_integration.py).

### Evidence Validation And Repair

Validation commands assess stored evidence and do not persist assessment rows:

```bash
tapdb --config <path> validation assess <EUID>
tapdb --config <path> validation revalidate <EUID>
tapdb --config <path> validation editor-data <EUID>
```

Repairs are explicit evidence objects. Creating a repair leaves the subject
unchanged. Set `TAPDB_CONFIG` and `ATTRIBUTION` to absolute paths for the
target config and authenticated attribution JSON. Use the exact
`SUBJECT_EUID` from the owning service and an explicit display `ACTOR`.
Preview without writing first if you need to review the proposed repair.

```bash
tapdb --config "$TAPDB_CONFIG" objects repair \
  --actor "$ACTOR" --euid "$SUBJECT_EUID" \
  --reason "correct observed metadata" \
  --repair-json '{"properties":{"example":"value"}}'
```

The next command **writes immediately**. Use it only after any required
review. Omit it if you already submitted the repair via `objects repair --apply`.

```bash
tapdb --config "$TAPDB_CONFIG" --attribution "$ATTRIBUTION" \
  repair create "$SUBJECT_EUID" --actor "$ACTOR" \
  --reason "correct observed metadata" \
  --payload-json '{"properties":{"example":"value"}}'
```

The authenticated attribution supplies the audit identity. A display name
confers no authority. Keep the returned `repair_euid`, `subject_record_revision`
and, for an instance, `lineage_euid`. The instance and its repair evidence
are connected by `has_repair_evidence`. See [historical examples](tapdb-18-release-notes.md#trace-a-specimen-at-two-boundaries).

Template validator lookup is taxonomy-first through the database template row.
`generic_template.validator_ref` is physical schema state; validator behavior is
governed evidence and assessment output remains ephemeral unless a future
regulated report is explicitly published.

## Status And Info

`tapdb info` is the operator-facing status surface. It reports:

- TapDB package, Python, Meridian, and Git revision/dirty status
- exact config path, SHA-256 fingerprint, and namespace identity
- database reachability plus the non-secret target and schema names
- domain, owner, tenant-scope, backup-storage, UI, and DAG status

The payload never includes passwords, tokens, environment dumps, raw config, or
Cognito settings. Both `tapdb --config <path> --json info` and the retained
command-local form `tapdb --config <path> info --json` emit the same sanitized
JSON contract.

It performs a bounded best-effort `psql` probe when available. The shared
payload implementation lives in
[`daylily_tapdb/runtime_info.py`](../daylily_tapdb/runtime_info.py); CLI and the
canonical GUI/API render that same contract.
The canonical top-level keys are `format`, `package`, `python`, `meridian`,
`git`, `config`, `database`, `scope`, `storage`, `ui`, and `dag`. Target,
schema, and namespace values exist only in their corresponding nested sections;
there are no duplicate top-level compatibility aliases.

## UI Runtime

For standalone [Cognito 4 sign-in](cognito-native-admin.md), install the
`gui` extra. An [embedded host](integration-and-embedding.md) can instead
resolve the user from its own authenticated session. The host owns the
login redirect, access decision and logout for that session.

The canonical GUI is managed separately from the database, but still inside
the TAPDB namespace model. The standalone process and host-mounted form both
use `daylily_tapdb.gui`; there is no separate `admin.main` web application.

Relevant commands:

```bash
tapdb --config <path> ui start
tapdb --config <path> ui stop
tapdb --config <path> ui status
tapdb --config <path> ui restart
tapdb --config <path> ui logs
```

The GUI server supports foreground/background operation, explicit port and host
overrides, and explicit TLS certificate overrides. The command adapter lives in
[`daylily_tapdb.cli.admin_server`](../daylily_tapdb/cli/admin_server.py) and
loads the same `create_tapdb_gui_app(...)` factory used for embedding.

## Aurora

The community suite targets PostgreSQL 18.6. For Aurora PostgreSQL 18.6.2,
set the RDS engine version and provider contract to `18.6`. The writer
fence requires PostgreSQL version number `180006` and an exact
`pg_catalog.aurora_version()` result of `18.6.2`. A different build
blocks the operation. Existing targets keep their configured versions.
The [operator image](operator-migrations.md) provides client tools and
does not run a database server.

Aurora support is available, but it is optional infrastructure rather than the
default developer path. Every operation still requires one exact config,
explicit AWS profile and region, TLS trust path, physical database/schema, and
distinct operator/runtime principals. When a transport tunnel uses a different
local port, `target.server_port` carries the verified PostgreSQL server port for
IAM signing; TapDB does not guess it.

- `tapdb aurora ...` manages cloud cluster lifecycle.
- `tapdb db ...` still owns the logical database operations.
- `tapdb db runtime-principal bootstrap` plans offline by default; `--apply`
  creates/validates only the constrained runtime login and exact-database
  `CONNECT`.
- `tapdb db runtime-principal bind --receipt <absolute-new-path>` stages the
  exact catalog/scope plan; the unchanged receipt plus `--apply` performs the
  bind and writes a distinct result.
- Membership in an Aurora administrative role is not treated as blanket
  PostgreSQL superuser authority. Complete operator visibility and the runtime
  role's lack of elevation, managed-schema/startup DDL, broad default
  privileges, and unmanaged-object access are verified from the target
  catalogs.
- Bootstrap alone does not revoke database `TEMP`. The reviewed bind
  revokes it from `PUBLIC` and the runtime login and requires the login's
  effective `TEMP` privilege to be false. Check which other roles relied on
  the public grant. The plan preserves existing operator maintenance access.
  Recreate old runtime connections separately. Binding leaves existing
  sessions and their temporary objects in place. See [service readiness](service-readiness.md).

### How do I bind a graph reader?

Use a separate runtime login on the existing database. Supply its own explicit
configuration, issuer and authorized tenant scope. Run the normal bootstrap,
then use `db runtime-principal bind --read-only --receipt` with an absolute
receipt path. Review the plan and repeat that command with `--apply`, keeping
`--read-only` and the same receipt. The receipt records the selected grants.

The reader gets schema usage and SELECT on `generic_template`,
`generic_instance` and `generic_instance_lineage`. Standard row policies govern
visibility. The reader receives no sequence, audit table or data modification
privileges. The database must already deny PUBLIC TEMP. Adding a reader leaves
the other logins and database-wide grants unchanged.

## Scoped configuration updates

`tapdb --config ABSOLUTE_CONFIG_PATH db-config update` requires only the
sections selected by its supplied options. Issuance-profile and operator
credential updates do not require a standalone GUI `admin` section in an
embedded service configuration. Unrelated GUI, backup and safety sections are
left unchanged; no missing sections or defaults are generated. Editing a
missing section fails explicitly.

For the pinned operator image, native migration stages, progress, and preserved
versus fresh upgrade flows, see [operator migrations](operator-migrations.md).

### Provisioning a private writer

The caller supplies the VPC, two or more private database subnets in
different availability zones and the runner's security group. Creation adds
one PostgreSQL ingress rule from that group on port 5432. It never discovers
subnets or opens an address range. The runner template is in
[qualification-runner.yaml](../tools/aurora/qualification-runner.yaml).

Use a new target with a cluster identifier, explicit database, schema,
region, AWS profile, TLS trust bundle and distinct password-mode users.
Omit the endpoint and secret references until CloudFormation supplies them.

Both `aurora create` and `bootstrap aurora` can reference existing parameter
groups at creation. The example selects both. Omit either optional flag
independently to leave that resource's group unspecified. Use the cluster
group for the cluster and the instance group for the writer. TapDB does
not create, discover or edit either group.

```bash
tapdb --config "$CONFIG" aurora create --region "$REGION" \
  --stack-name "$STACK" --cloudformation-role-arn "$EXECUTION_ROLE" \
  --vpc-id "$VPC" --subnet-id "$SUBNET_A" --subnet-id "$SUBNET_B" \
  --runner-security-group-id "$RUNNER_GROUP" --instance-class "$CLASS" \
  --cluster-parameter-group-name "$CLUSTER_PARAMETER_GROUP" \
  --writer-parameter-group-name "$WRITER_PARAMETER_GROUP" \
  --engine-version 18.6 --cost-center "$COST_CENTER" --project "$PROJECT"
```

The SDK requires `tapdb-cost-center` and `tapdb-project` in `AuroraConfig.tags`.
The CLI sets these keys from `--cost-center` and `--project`. Stack discovery
uses the `tapdb-project` key with a value starting with `tapdb-`. Existing
stacks with different tag keys require separate retagging for discovery.

Creation records the selected names in the stack's own template.
`AuroraStackManager.update_stack` rejects group selections and preserves
the deployed template when updating other parameters and tags. It omits
both group keys, including for older stacks, and leaves later template
revisions unapplied.

Foreground creation writes the writer endpoint and both secret references to
the selected config. For background creation, put the exact stack name in
the unbound config first. After CloudFormation succeeds, run
`tapdb --config "$CONFIG" aurora bind-created --stack-id "$STACK_ARN"`.
A failed creation retains resources for explicit disposition.

The runner needs network access to the writer and permission to resolve the
two named secrets. The provider profile needs `rds:DescribeDBClusters` on
this cluster for protected recovery. Use `tapdb --config "$CONFIG" aurora version`
on the runner before setup. It uses the authenticated operator connection
and rejects a reader or a different build. Run runtime-principal bootstrap,
schema apply, template seeding and the receipt-bound bind as described in
[service readiness](service-readiness.md). Core templates use a global
operator transaction. The immutable application tenant scope is unchanged.

## Compare independent reads

The [benchmark kit](../tools/db_loadtest/README.md) is opt-in and separate
from CI. Use a dedicated non-production target. Population and some
diagnostics commit changes. Follow [setup](../tools/db_loadtest/SETUP.md)
to prepare a 1,000-object dataset and the absolute path variables below.
Run from the kit directory with a client supporting both read modes.
Set `REVISION` and `SCHEMA_REVISION` to the actual client and schema revisions.

```bash
run_payload_comparison() {
  local label="$1"
  shift
  python -m tapdb_benchmark \
    --config "$TARGET_CONFIG" --environment "$ENVIRONMENT" \
    --state "$PRIVATE_STATE" --out "$RESULTS" --label "$label" \
    --revision "$REVISION" --schema-revision "$SCHEMA_REVISION" --pool 8 \
    closed --size 1000 --clients 1 4 8 --warm 5 --seconds 20 \
    --telemetry client "$@"
}

run_payload_comparison current-session --work W-1/payload
run_payload_comparison independent --work W-1/independent \
  --execution-processes auto --execution-workers 8
```

These cases return equivalent plain payloads and measure the full call.
The kit gives the workload pool zero overflow. Its observer is separate.
Only `W-1/independent` takes `--execution-processes` and `--execution-workers`.
The separate `--processes` option measures the `W-1/typed` driver.
For a matched tuning comparison, pass the same `--work-mem-kb`,
`--max-parallel-workers-per-gather` and `--query-cache-size` values to both
calls. Compare useful completions, latency, errors and CPU at each client
count before deciding which configuration fits the workload.
See [read diagnostics](../tools/db_loadtest/READS.md) and
[study design](../tools/db_loadtest/STUDY.md).
