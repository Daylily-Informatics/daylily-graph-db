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

### Independent reads in Python

Use `read_objects` for separate committed reads that can overlap. Pass the
runtime connection and selectors for persisted objects. The result preserves
input order and duplicates. Each payload comes from its own scoped transaction,
so a batch can observe different committed versions. For a shared transaction
or access to pending writes, use `get_object(session, selector)` in the caller's
`session_scope`.

```python
from daylily_tapdb import TAPDBConnection
from daylily_tapdb.performance import PostgreSQLTuning
from daylily_tapdb.services.object_operations import ObjectSelector, read_objects


def open_catalog(runtime_target):
    # Supply the same explicit connection, identity and runtime credentials
    # used for ordinary TAPDBConnection sessions.
    return TAPDBConnection(
        **runtime_target,
        pool_size=4,
        max_overflow=0,
        query_cache_size=64,
        tuning=PostgreSQLTuning(work_mem_kb=512, max_parallel_workers_per_gather=0),
    )


def load_instances(connection, issued_keys):
    selectors = (ObjectSelector(record_type="instance", euid=k) for k in issued_keys)
    return read_objects(connection, selectors, max_workers=2)
```

Keep the connection open across calls and close it at shutdown. The default
`max_workers=1` runs inline. Larger values create threads for this call only,
up to the configured `pool_size`. All callers share the same engine. The
example allows four simultaneous database connections in total, with no
overflow. Each worker receives the calling request's attribution. A missing,
hidden or soft-deleted record raises the same lookup error as a single read.
Set `include_deleted=True` explicitly to include visible soft-deleted rows.

The numbers above illustrate resource controls. Omit `tuning` and
`query_cache_size` to keep PostgreSQL and SQLAlchemy defaults. These are
Python constructor options. The engine caches compiled SQL, never object data.
`query_cache_size=0` disables its compiled cache. PostgreSQL applies
`work_mem_kb` in KiB per operation and `max_parallel_workers_per_gather`
per Gather node on new runtime connections. Existing URL startup options
cannot be combined with `tuning`. Neither setting changes the server parameter
group or the admin pool.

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
- `objects` provides governed search, exact lookup, narrow updates, repair, and
  soft deletion.
- `backup` is the backup and recovery lifecycle: `plan`, `create`, `verify`,
  `list`, `restore-plan`, `restore`, `rehearse`. See
  [`docs/backup-and-recovery.md`](backup-and-recovery.md). The older
  `tapdb db data backup`/`restore` commands are deprecated in favour of this
  group.
- `ui` manages the canonical TapDB GUI server process.
- `bootstrap` is the one-command orchestration path.
- `users` manages actor-backed TAPDB auth users.
- `cognito` runs Daycog 4.0.0 with the flat config selected by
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
TapDB 15 pins `meridian-euid==2.0.2`. The new Base23 contract has
specification version `2.0.0`. A package install does not change the active
issuer. See [Upgrading to TapDB 15](upgrading-to-15.md) for the policy inputs,
registry revision, role assignments and the reviewed transition.

The package references [Meridian registry 0.3.0](https://github.com/lsmc-bio/meridian-registry/releases/tag/0.3.0).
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

Repairs are explicit evidence objects. Creating a repair does not mutate the
subject object:

```bash
tapdb --config <path> repair create <EUID> \
  --reason "correct observed metadata" \
  --payload-json '{"properties":{"example":"value"}}'
```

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

The release suite targets PostgreSQL 16.13 only. The Aurora configuration,
CloudFormation template, bootstrap command and cluster creation command
default to that version. An existing target keeps its configured version.
The native Aurora writer fence requires the 16.13 provider contract.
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

## Scoped configuration updates

`tapdb --config ABSOLUTE_CONFIG_PATH db-config update` requires only the
sections selected by its supplied options. Issuance-profile and operator
credential updates do not require a standalone GUI `admin` section in an
embedded service configuration. Unrelated GUI, backup and safety sections are
left unchanged; no missing sections or defaults are generated. Editing a
missing section fails explicitly.

For the pinned operator image, native migration stages, progress, and preserved
versus fresh upgrade flows, see [operator migrations](operator-migrations.md).
