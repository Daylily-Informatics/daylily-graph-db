# TapDB 17.0.0 upgrade guide

Use Python 3.12 or later. The database targets are PostgreSQL 18.6 and
Aurora PostgreSQL 18.6.2. A package install neither upgrades a database nor
activates an issuer.

```bash
python -m pip install "daylily-tapdb==17.0.0"
```

Use the [install matrix](../README.md#install) for optional dependencies.
The console is optional. Core usage has no private login dependency.

## Decide what to change

| Starting point | Action |
| --- | --- |
| TapDB 15.x on PostgreSQL 16.13 | Plan the PostgreSQL transition separately. Follow the [engine migration guide](tapdb-16-release-notes.md) and [service acceptance procedure](service-readiness.md). A typed metadata migration cannot move a database. |
| TapDB 16 on PostgreSQL 18.6 or Aurora 18.6.2 | Keep the existing target and explicit identity policy. Check the service's required schema and packaged migration history. A compatible M-1 decision ends the procedure. |
| New installation | Configure an explicit runtime and operator, install the schema and seed templates using the [quick start](../README.md#quick-start). |
| Historical or cross-region copy | Select [historical inspection or fenced relocation](tapdb-16-release-notes.md#choose-the-operation). Keep the original identifiers and registry snapshots. A copy grants no issuance authority. |

## Changes that affect integrations

- A 15.x service cannot use the old PostgreSQL server with this release.
  Keep its existing compatible pin until it has an approved destination.
  Meridian EUID 2.1.0 retains specification 2.0.0. Preserve existing holder
  assignments, issuer scopes, reservations and inactive holds.
- **Breaking operator change.** A v1-to-v2 issuance transition requires
  `--apply --accept-euid-format-change 2.0.0` or the equivalent Python
  argument. Existing plan receipts need a new review. Package and schema
  updates retain historical issuance until an authorized transition.
  [Review the two formats and cutover procedure](identity-and-scoping.md#review-an-euid-format-change).
- The new typed command requires a versioned descriptor. Unsupported operations,
  incomplete evidence and stale plans stop before execution. M-2 adds one
  eligible nullable column and a marker. Include the typed asset digest as a
  dependency in subsequent descriptors. Review the service's schema baseline
  before deploying code that uses the field.
- Existing `db schema migrate` retains the full preservation path. An
  ambiguous or committed outcome requires journal reconciliation before
  any retry. A provider recovery point can replace a logical backup only
  under the documented [typed recovery contract](typed-migrations.md).
- Independent reads can allocate child processes on first use. Configure
  `execution.processes: 1` for a single process. Budget pool slots across
  processes. Existing session-scoped reads keep their transaction semantics.
- Search now projects fields directly. Code must not depend on incidental ORM
  identity-map population. The trigram index requires a separate operator
  action. Its build can block writes and its use depends on runtime policies.
- The benchmark kit pins this major release. Do not label an older kit's
  measurements as TapDB 17 results. Record service, database and kit revisions
  separately. Benchmarking and production adoption are separate from installation.

## New interfaces

| Interface | Contract |
| --- | --- |
| [QueryWindow and audit pages](query-windows.md) | UTC half-open intervals, composable expressions, optional default per operation and cursor-bound pagination. Existing calls retain unrestricted time visibility. |
| [Scoped diagnostics](debug-timing.md) | Opt-in spans for SQL, application phases, migration and connection handling. No row bodies or statement text. |
| [Runtime controls](runtime-and-cli.md) | Independent reader sizing, grouped reads, transaction tuning and operator inventory worker options. |
| [Batch creation](bulk-creation.md) | Flush objects before lineage in one caller transaction. Keep individual creation for child expansion or specialized identity claims. |
| [Search and graphs](search-and-graph.md) | Project selected columns, page the active frontier and hydrate retained objects under the original authorization rules. |
| [Migration classes](typed-migrations.md) | M-1 compatibility, M-2 metadata change, M-3 estimate only and M-4 full migration. |

## Adoption and rollback

Try one caller at a time. Remove a query window, disable timing or return to
individual object creation independently. Retain the existing authorized
writer until a cutover is approved. Removing a client option cannot undo
committed DDL, restore a database or release a fence. Keep any committed
column and its marker in the service's migration history. For uncertain
outcomes use the [original operator journal](operator-migrations.md).

The release carries no measured throughput multiplier. Use the [opt-in
benchmark kit](../tools/db_loadtest/README.md) for matched runs. Treat an
Aurora recovery rehearsal and service acceptance as separate evidence.
