# TapDB service readiness

This is the operator contract for preparing an existing TapDB-backed service
for inventory, recovery, schema migration, and service acceptance.

For TapDB 20, start with the [consumer migration guide](semantic-adaptor-migration.md).
Review existing tenant writers **before** installing the database policy.
Read the [18.0.0 changes](tapdb-18-release-notes.md) or
[17 upgrade guide](tapdb-17-release-notes.md) for those earlier versions.
A historical copy is for operator inspection only. Skip principal binding
and application startup for that copy. TapDB 17 and 18 target community PostgreSQL 18.6 and Aurora PostgreSQL
18.6.2. Keep the ordinary suite, empty Aurora installation and isolated
restore from PostgreSQL 16.13 as separate results. A successful restore
demonstrates a logical transfer. Each service still owns acceptance of
its upgrade method, database and runtime configuration.

TapDB supplies substrate evidence and guarded lifecycle operations. The service
still owns its data conversion, dependency pin, deployment, policy, runtime
configuration, maintenance window, acceptance tests, and cleanup.

## What changes for a service adopting semantic queries?

| Service responsibility | Decision to record |
| --- | --- |
| Meaning | Identify the owner, registry version, templates and relationship versions that establish the predicate. For example, distinguish participation in a run from contribution to a result. |
| Visibility | Scope the root, intermediate records, links and targets to the authenticated caller. Document what a complete answer covers. |
| Evidence | Retain the explanation used for a decision, including the rule, revisions and coverage. A later query reflects the then-current state. |
| External ownership | Decide which questions require another service's evidence. Expose gaps if the caller explicitly requests partial results. |
| Reference registration | Identify writers newly eligible under the [20.0.0 policy](tapdb-20-release-notes.md#who-can-create-an-object-reference). An explicit historical revocation stops migration for owner resolution. |

These decisions serve different purposes. A read client can adopt the
[semantic API](semantic-queries.md) without becoming a reference writer or
taking over identifier issuance.

## Recovery set: database plus external artifacts

A logical dump or provider snapshot is not a complete service recovery set.
Before changing a service, preserve these artifacts under their owning systems
and record their exact versions, checksums, or immutable references:

| Required artifact | Why the database backup does not contain it |
|---|---|
| Exact TapDB config for each source, control, and target | Config selects physical database, schema, runtime/operator principals, domain, owner, tenant scope, and safety policy. |
| Domain-code and prefix-ownership registries | Registry files are external identity authority; schema rows and sequence names are not substitutes. |
| TLS trust files and certificate deployment | `pg_dump --no-owner --no-acl` and RDS snapshots do not preserve client trust material or its deployment. |
| IAM policies, trust relationships, and explicit AWS profile selection | A database artifact cannot prove the caller's cloud identity or authorization. |
| Operator and runtime secret references plus a separately managed recovery method | TapDB receipts reject secrets. Never copy a secret value into a receipt, manifest, handoff, or repository. |
| PostgreSQL principal-state inventory | The owning system must capture login/role attributes, memberships, database/schema/object ownership and ACLs (including database `TEMP` grants and effective privileges), immutable domain/owner/tenant scope bindings, and IAM-to-database-role mapping. Do not record secret values. A `--no-owner --no-acl` dump and a later bootstrap/bind result do not preserve or prove the original state. |
| Service runtime files | Container/image digests, process definitions, environment-file references, mounted files, and application config are service-owned. |
| External receipt journals and their head anchors | Allocator intents, writer-fence state, recovery floors, and ambiguous outcomes live outside the restored database. |
| Deployment and acceptance receipts | A restored schema does not prove that a consumer was pinned, deployed, rebound, or accepted. |

Missing external artifacts are a hard recovery blocker. Do not infer a database
name, schema, principal, registry, TLS path, profile, receipt root, or service
deployment identity from another environment.

## Public interfaces

Use one existing absolute config path on every CLI invocation:

```bash
tapdb --config /abs/path/to/tapdb-config.yaml --json <command>
```

The service-readiness CLI groups are:

| Purpose | Public command |
|---|---|
| Catalog-complete identity/source evidence | `tapdb db identity inventory` |
| Preservation comparison | `tapdb db identity verify` |
| Allocator plan/apply | `tapdb db sequences advance` |
| [Close the source for an explicit relocation](writer-handoff.md) | `tapdb db sequences handoff` |
| Final allocator floor check | `tapdb db sequences verify` |
| Stalled fence or lost-acknowledgement reconciliation | `tapdb db sequences reconcile` |
| Offline runtime-principal plan and CONNECT-only preparation | `tapdb db runtime-principal bootstrap` |
| Receipt-bound runtime database/schema binding and `TEMP` confinement | `tapdb db runtime-principal bind` |
| Backup, verification, staged restore, and rehearsal | `tapdb backup ...` |

The public Python entry points, for callers that already own the transaction
and explicit target construction, are:

```python
from daylily_tapdb.backup import (
    capture_source_contract,
    create_backup,
    plan_backup,
    plan_restore,
    restore_backup,
    verify_backup,
)
from daylily_tapdb.identity_inventory import (
    capture_identity_inventory,
    verify_identity_inventory,
)
from daylily_tapdb.runtime_principal import (
    bind_runtime_principal,
    bootstrap_runtime_principal,
)
from daylily_tapdb.sequences import (
    apply_sequence_advance_plan,
    build_sequence_advance_plan,
    capture_sequence_inventory,
    verify_sequence_floors,
)
```

Do not replace these interfaces with raw SQL, private module imports, direct
`pg_dump`/`pg_restore` commands, or a second allocator implementation.

## Versioned evidence

Receipts are JSON-compatible and checksum-bound. Treat an unknown version,
digest mismatch, missing physical identity, missing journal head, or changed
reviewed plan as a refusal, not a warning.

| Evidence | Version marker |
|---|---|
| Historical source contract | `tapdb-source-contract/v1` |
| Identity inventory / verification | `tapdb-identity-inventory/v1` / `tapdb-identity-verification/v1` |
| Sequence inventory / plan / apply / verification | `tapdb-sequence-inventory/v1` / `tapdb-sequence-advance/v1` / `tapdb-sequence-apply/v1` / `tapdb-sequence-verification/v1` |
| Writer fence / takeover / quarantine verification | `tapdb-writer-fence/v1` / `tapdb-writer-fence-takeover/v1` / `tapdb-writer-quarantine-verification/v1` |
| Recovery floor / recovery family | `tapdb-recovery-floor/v1` / `tapdb-recovery-family/v1` |
| Runtime-principal plan/result | `tapdb-runtime-principal/v1` |
| Migration preflight | `tapdb-migration-receipt/v1` |
| Backup manifest | manifest schema version `2` |

The following are the minimum consumer-facing shapes. They are sealed by the
named public interface; operators supply inputs and paths, but do not handwrite
or edit a sealed receipt.

| Artifact | Required keys and types | Generation authority |
|---|---|---|
| Recovery family | `schema_version: str`, canonical `family_id: UUID str`, `origin: {target, physical_target}`, sorted unique `receipts_dirs: list[str]` of existing canonical absolute roots, `sha256: str` | `tapdb db identity inventory --new-recovery-family-id ... --family-receipts-dir ... --family-receipt <new-file>`; library callers use `build_recovery_family(...)`. |
| Historical source contract | `schema_version: str`, exact `source_version: str`, `source_version_evidence: "operator_declared"`, complete `identity_inventory: object`, complete `sequence_inventory: object`, optional unchanged `recovery_family: object`, `sha256: str` | `tapdb db identity inventory --source-version ... --receipt <new-file>`; library callers use `capture_source_contract(...)`. |
| Sequence advance plan | `schema_version: str`, `schema_name: str`, exact `target: object`, sealed `inventory: object`, `floors: list[{name: str, value: int, source: str}]`, `advances: list[{name: str, floor: int, next_value: int}]`, `sha256: str`; a family plan also carries `recovery_family`, `input_floors`, and `family_state_sha256` | Dry-run `tapdb db sequences advance --receipt <new-file> ...`; library callers use `build_sequence_advance_plan(...)`. Apply requires that unchanged preflight receipt. |
| Writer fence | `schema_version: str`, `phase: "acquired"`, exact `target` and `physical_target`, `fence: object`, allocator `inventory_sha256`, connection/control/provider evidence, original database ACL, intent IDs, and `sha256`; family operations also carry the unchanged `recovery_family` | `tapdb db sequences advance --apply --establish-writer-fence --control-config ... --receipts-dir ...`; the library authority is `acquire_database_writer_fence(...)`. It must be validated and later released or reconciled through the public sequence lifecycle. |
| Runtime-principal bind plan/result | Both carry `format: "tapdb-runtime-principal/v1"`, `operation: "bind"`, exact `target: object`, `database_access: {acl: str|null, runtime_connect: bool, runtime_temp: bool, operator_temp: bool, operator_temp_after_revokes: bool}`, exact `database_revokes: list[{database: str, grantee: str, grantee_kind: "public"|"role", privileges: ["TEMPORARY"]}]`, `operator_database_grants: list[{database: str, grantee: str, privileges: ["TEMPORARY"]}]`, `runtime_session_requirement: {action: "close_and_recreate_pre_binding_runtime_sessions", verified: false, performed_by_bind: false, reason: str}`, and `sha256: str`. The planned receipt has `status: "planned"`; the result has `status: "applied"`, `plan_sha256: str`, `runtime_temp_denied: true`, and `privileges_verified: true`. `runtime_temp_denied` certifies the effective privilege check only, not session closure or removal of existing temporary objects. | Dry-run `tapdb db runtime-principal bind --receipt <new-file>` writes the plan. The same command with the unchanged receipt and `--apply` writes a separate result next to it. Library callers use `bind_runtime_principal(...)`; operators must not handwrite or edit either sealed receipt. |
| Restore `recovery_source` payload | JSON object with exact `purpose`. `historical_copy` preserves the archived identity in an operator-only copy. Include the exact `recovery_family` when the backup declares one. `isolated_rehearsal` requires `{"purpose": "isolated_rehearsal"}` and, when present in the backup contract, its unchanged `recovery_family`. `fenced_source_recovery` requires `purpose`, the freshly captured sealed `source_contract`, its verified `writer_fence` (or the separately supplied quarantine receipt), canonical absolute `source_receipts_dir`, and unchanged `recovery_family`. | The operator composes this input only from the public source-contract, family, fence/quarantine, and journal outputs. `tapdb backup restore-plan` validates it against live/source history and binds it into the reviewed plan fingerprint; `tapdb backup restore` accepts only the unchanged validated payload. |

`fenced_migration` is the exact purpose recorded internally by the public
receipt-bound schema-migration path. It is not a substitute restore purpose and
must not be placed in `recovery-source.json`.

The physical target binding includes the authenticated database, database OID,
server address, and server port in addition to the explicit config identity.
Receipt IDs are unique only inside their journal root; identify a receipt by
both journal root and receipt ID.

## Required lifecycle

Complete the stages in order. A later stage does not waive an earlier receipt.

### 1. Inventory the exact source

Record the service source commit, installed TapDB distribution/version, exact
config checksum, database/schema identity, external artifact inventory, and a
read-only historical source contract.

```bash
tapdb --config /abs/path/to/source-config.yaml --json \
  db identity inventory \
  --source-version <exact-source-tapdb-version> \
  --sequence-mappings /abs/path/to/verified-sequence-mappings.json \
  --receipt /abs/path/to/evidence/source-contract.json
```

`--source-version` is an operator declaration tied to the physical inventory;
it is never inferred from an application version. Unknown allocator mappings,
incomplete physical tables, unreadable identities, or a source that changed
during capture fail the stage.

The preceding command is the non-family form. For recovery that can span the
source and replacements, use the following alternative with distinct new
output files. Create every intended journal root first. The operator supplies
the canonical UUID and repeats `--family-receipts-dir` for the source and every
planned replacement:

```bash
tapdb --config /abs/path/to/source-config.yaml --json \
  db identity inventory \
  --source-version <exact-source-tapdb-version> \
  --sequence-mappings /abs/path/to/verified-sequence-mappings.json \
  --new-recovery-family-id <operator-chosen-canonical-uuid> \
  --family-receipts-dir /abs/path/to/source-journal \
  --family-receipts-dir /abs/path/to/replacement-a-journal \
  --family-receipts-dir /abs/path/to/replacement-b-journal \
  --family-receipt /abs/path/to/evidence/recovery-family.json \
  --receipt /abs/path/to/evidence/source-contract-with-family.json
```

The family descriptor is immutable. It must retain the origin's configured and
physical identity and the complete sorted set of source/replacement journal
roots. TapDB does not discover related roots from names or directories. Add a
replacement only through the reviewed recovery lifecycle; never edit a sealed
descriptor or omit an older root.

### 2. Prepare the target principal

Create an offline configuration-only plan first. It performs no connection or
credential lookup:

```bash
tapdb --config /abs/path/to/target-config.yaml \
  db runtime-principal bootstrap \
  > /abs/path/to/evidence/runtime-principal-bootstrap.plan.json
```

Review the configured target identity and principal attributes. The offline
plan cannot claim an observed physical identity. Applying bootstrap
authenticates and verifies the configured physical target, creates or validates
only the configured constrained runtime login, and grants only `CONNECT` on the
configured existing database (plus explicit non-admin `rds_iam` membership
when configured):

```bash
tapdb --config /abs/path/to/target-config.yaml \
  db runtime-principal bootstrap --apply \
  > /abs/path/to/evidence/runtime-principal-bootstrap.result.json
```

Bootstrap does not create the database, apply schema, seed data, grant schema
access, bind runtime scope, or change database `TEMP` privileges. It remains a
CONNECT-only principal-preparation step. Role collision, elevation, unexpected
membership/settings, effective database `CREATE`, or an incomplete operator
authority check is a hard failure.

### 3. Back up and restore with explicit recovery authority

For a move from PostgreSQL 16, follow the [source provider and quarantine
requirements](pg16-relocation.md) alongside these steps.

Plan and capture from the unchanged source contract and recovery family:

```bash
tapdb --config /abs/path/to/source-config.yaml --json backup plan \
  --class full \
  --source-contract /abs/path/to/evidence/source-contract-with-family.json \
  --recovery-family /abs/path/to/evidence/recovery-family.json

tapdb --config /abs/path/to/source-config.yaml --json backup create \
  --class full \
  --source-contract /abs/path/to/evidence/source-contract-with-family.json \
  --recovery-family /abs/path/to/evidence/recovery-family.json

tapdb --config /abs/path/to/source-config.yaml --json backup verify \
  --backup-id <backup-id> --level deep
```

An ordinary recovery apply must name the destination database and unchanged
schema explicitly. Stage with the same source/fence/control/provider evidence
that apply will use, retain the returned `plan_fingerprint`, and then apply the
unchanged plan:

```bash
tapdb --config /abs/path/to/target-config.yaml --json backup restore-plan \
  --backup-id <backup-id> \
  --mode isolated \
  --target-database <exact-new-database> \
  --target-schema <exact-source-schema> \
  --recovery-source /abs/path/to/evidence/recovery-source.json \
  --control-config /abs/path/to/control-config.yaml \
  --provider-contract /abs/path/to/evidence/provider-contract.json \
  --source-config /abs/path/to/source-config.yaml \
  --source-control-config /abs/path/to/source-control-config.yaml \
  --source-provider-contract /abs/path/to/evidence/source-provider-contract.json \
  --quarantine-receipt /abs/path/to/evidence/quarantine.json

tapdb --config /abs/path/to/target-config.yaml --json backup restore \
  --backup-id <backup-id> \
  --mode isolated \
  --target-database <exact-new-database> \
  --target-schema <exact-source-schema> \
  --plan-fingerprint <reviewed-fingerprint> \
  --recovery-source /abs/path/to/evidence/recovery-source.json \
  --control-config /abs/path/to/control-config.yaml \
  --provider-contract /abs/path/to/evidence/provider-contract.json \
  --source-config /abs/path/to/source-config.yaml \
  --source-control-config /abs/path/to/source-control-config.yaml \
  --source-provider-contract /abs/path/to/evidence/source-provider-contract.json \
  --quarantine-receipt /abs/path/to/evidence/quarantine.json
```

Only `tapdb backup rehearse` owns its UUID-qualified disposable rehearsal name.
That does not authorize TapDB or an operator to infer the name of an actual
recovery database. In-place recovery is destructive and requires its separate
policy and typed-target approval; it is not an ordinary service-conversion
path.

A writable recovery reports `principal_binding_required: true`. Database
restoration does not reactivate runtime access. A [historical copy](tapdb-16-release-notes.md)
reports `historical_copy: true` and `principal_binding_required: false`.
It must stay isolated and cannot be promoted by principal binding.

### 4. Apply the reviewed schema migration

Use `tapdb db schema migrate` through the explicit target config and the
receipt-bound migration flow. Migration requires the verified writer fence and
external receipts directory recorded during preflight. Do not run migration
SQL directly, infer historical table coverage, or treat a warning-only identity
comparison as acceptance.

The migration must preserve every original UID/EUID, creation identity, audit
row, lineage edge, application table, prefix binding, and allocator definition
unless an explicit conversion manifest names the permitted non-identity
transformation. Existing stored prefixes remain immutable even if a service's
historical template binding differs.

### 5. Perform the service-owned conversion

At this point the owning service updates its exact dependency pin and lock,
applies its domain conversion, binds its external registries/runtime files, and
runs application tests. Before the later runtime-principal bind apply, the
service owner must stop new runtime work and close every existing connection or
pool session for the configured runtime principal. TapDB does not terminate
those sessions automatically. The named plan rows consume the shared TapDB
prerequisites above, while their remaining pin, conversion, deployment,
cleanup, and acceptance work is service-owned. The relevant cross-repo plan
rows are:

- Dewey L02, L04, and L05.
- Bloom T10-00, T10-01, and the TapDB part of MG01.
- Ursa DB01 and the TapDB parts of DB04 through DB07.

Do not deploy or clean up the old service/database until final verification and
service acceptance are complete.

### 6. Verify identities, floors, and runtime binding

Capture the final target inventory and compare it with the original contract:

```bash
tapdb --config /abs/path/to/target-config.yaml --json \
  db identity verify \
  --before /abs/path/to/evidence/source-contract-with-family.json \
  --conversion-manifest /abs/path/to/evidence/conversion-manifest.json \
  --sequence-mappings /abs/path/to/verified-sequence-mappings.json

tapdb --config /abs/path/to/target-config.yaml --json \
  db sequences verify \
  --floors /abs/path/to/evidence/retained-floors.json \
  --sequence-mappings /abs/path/to/verified-sequence-mappings.json \
  --recovery-family /abs/path/to/evidence/recovery-family.json
```

Every supported generator must be positive, noncycling, mapped by verified
catalog evidence, and strictly beyond all source, target, reserved, aborted,
probe, migration, and recovery floors. Cached generators require a real writer
fence and closure of other allocator sessions; table locks or an empty queue
are not equivalent.

Then plan and apply runtime binding against the unchanged target:

```bash
tapdb --config /abs/path/to/target-config.yaml \
  db runtime-principal bind \
  --receipt /abs/path/to/evidence/runtime-bind.plan.json

tapdb --config /abs/path/to/target-config.yaml \
  db runtime-principal bind \
  --receipt /abs/path/to/evidence/runtime-bind.plan.json --apply
```

Apply writes a separate result next to the reviewed plan. Binding grants exact
database `CONNECT`, managed-schema privileges, proven managed sequence access,
and immutable runtime scope. It must deny managed-schema and startup DDL,
elevation, broad default privileges, and access to preserved service objects
that TapDB does not own. The reviewed plan must inventory the exact database
ACL and effective `TEMP` privilege, disclose revocation of database `TEMP` from
both `PUBLIC` and the configured runtime principal, and disclose any explicit
operator `TEMP` grant needed to preserve operator maintenance access. Apply
must verify that the runtime principal's effective database `TEMP` privilege is
false. Revoking `PUBLIC` affects every other role that relied on that implicit
database grant; each such role must receive an explicit reviewed grant or stop
using temporary objects. An application that needs temporary tables or
sequences requires an explicit design change, not a silent compatibility
allowance. Revocation uses `RESTRICT`; dependent grants fail the apply rather
than being silently cascaded away.

After apply succeeds, recreate the service's runtime connections and verify the
new sessions use the configured runtime principal and cannot create temporary
objects before application acceptance. Binding does not terminate old
sessions, remove temporary objects that already exist, or prove that existing
objects were removed. The schema-qualified allocator correction remains
required defense in depth and must still be independently qualified; `TEMP`
denial does not replace it.

### 7. Run service acceptance

The service owner must prove the exact source and package pin, deployment
identity, runtime principal, config/registry/TLS/IAM rebinding, application data
conversion, closure and recreation of runtime sessions, effective `TEMP=false`
on a newly created runtime connection, API/GUI behavior, rollback posture, and
acceptance tests. A passing TapDB migration or restore is prerequisite evidence,
not service acceptance.

## Writer fence and ambiguous outcomes

`db sequences advance` creates a dry-run plan receipt by default. Apply requires
the unchanged preflight, an external receipt directory, and either a verified
fence receipt or `--establish-writer-fence` with a different explicit control
database. The gate must remain closed through commit, reconciliation, and
verified release.

### Sequence positions during Aurora migrations

PostgreSQL can log future sequence positions before the application asks for
them. A page rebuilt from that log can therefore advance the visible counter
even with all writers stopped. A forward jump alone cannot identify its cause.

For pending Aurora schema changes, the preflight records the generators with
outstanding WAL lookahead under `allocator_recovery.sequence_refresh`. Review
the names, cache sizes and `log_cnt` values. A dry run never changes them.
Under the writer fence, TapDB records this plan in the recovery intent and
reapplies each generator's existing `CACHE` setting within the SQL transaction.
On the supported PostgreSQL version this writes the current position with
no outstanding lookahead. The operation requires permission to alter those
sequences. It preserves the cache size, called flag and next unreserved value.
The normal allocator floor plan still governs any reviewed advances.

If the position moves before the fence, review activity and prepare a new
preflight. If the fence has closed, retain the original intent and use the
native recovery procedure. A changed position after commit still blocks
release. Never edit an old receipt or replay a committed migration.

### A committed migration with pending recovery

`MIGRATE_COMMITTED_RECOVERY_PENDING` means PostgreSQL acknowledged the SQL
commit and the subsequent comparison found a difference. **Do not rerun
`--apply`.** Keep writers off and retain the original journal and every
reserved allocator floor. The CLI returns exit code 1. It identifies the
first identity finding, a changed allocator field, or both. A difference in
schema metadata alone can stop release. This message does not establish
record loss.

Use the reported journal directory and distinguish the **recovery intent**
from the **writer fence intent**. When the CLI established the fence it
prints both IDs. Use the original fence intent for a takeover review.
Review the observed state and complete native recovery before authorizing
access. The operations log records the discrepancy, while the journal
remains the authority for recovery and release.

### Unknown commit outcome

If a process dies or the commit acknowledgement is lost:

1. Keep the durable intent and all reserved floors.
2. Leave the target operator-only until the outcome is established.
3. Use `db sequences reconcile` with the exact journal root and exact stalled
   intent receipt ID.
4. Record `committed` or `rolled_back` only from authoritative evidence.
5. When the transaction outcome cannot be established, record an independently
   validated observed-only reconciliation and retain its conservative floors.
6. Create a new reviewed plan only after the prior intent has a recognized
   terminal reconciliation.
7. Verify gate release and session closure separately.

Observed-only means “the fenced physical state was measured.” It does not mean
the old operation committed. Never retry past an ambiguous intent, overwrite a
journal, drop a family root, or relabel an observation as success.

## Service source crosswalk

These are source-contract inputs, not claims about deployed binaries:

| Service plan rows | Exact source basis | Shared TapDB prerequisites | Remaining service-owned work |
|---|---|---|---|
| Dewey L02/L04/L05 | Historical TapDB `9.0.9`; service inventory must be captured by its owner | Published exact release, identity/allocator inventory, principal lifecycle, backup/restore, migration preservation, and recovery floors | Pin and lock, replacement database, domain/data/config conversion, rehearsal, deployment, cutover, cleanup, and acceptance |
| Bloom T10-00/T10-01 and TapDB part of MG01 | Source commit `948bc487415899eb50f024f2d421066a061f0a48`; `pyproject.toml` pins `9.0.10`; lock resolves TapDB commit `12351b832276d35228527c3c9596e5d60e7c7824`; `9.0.10` schema assets are byte-equivalent to `9.0.9` | Published exact release, allocator/recovery/principal/backup/migration substrate | Pin adoption, assertion/template conversion, in-place service migration, deployment, cleanup, and acceptance |
| Ursa DB01 and TapDB parts of DB04–DB07 | Historical TapDB `9.0.9`; service inventory must be captured by its owner | Published exact release, principal lifecycle, backup/migration, and allocator/recovery substrate | Source-plan pin amendment, typed-reference/policy conversion, deployment, cutover, cleanup, and acceptance |

Each service must still capture its actual installed package, source commit,
config, physical database, and registry evidence before conversion.

## Rehearsing a logical transfer from 16.13

Use separate, disposable databases with the same schema name. Run the
[application cases](../tools/aurora/qualification.py) only on dedicated
fixtures. They create attributed objects for a primary tenant and exactly
one additional authorized tenant, and expect a third tenant to be denied.
The fresh case delivers one outbox event to an in-process receiver. Never
point it at a shared queue. Run these cases explicitly, outside normal CI.

```bash
"$CANDIDATE_PYTHON" "$CASES" --case fresh --config "$FRESH_CONFIG"
"$RELEASE_15_0_2_PYTHON" "$CASES" --case source --config "$SOURCE_CONFIG" > "$SOURCE_RESULT"
```

Pause writes, capture the 15.0.2 source inventory and make a native full
backup. Retain the original scope, including the absolute config identity
and operator and runtime role names. Follow the isolated restore procedure
above with an explicit control database on the destination writer. Keep
a quarantined database closed and retain its journal. After a successful
restore and receipt-bound principal bind, run the last case.

```bash
"$CANDIDATE_PYTHON" "$CASES" --case restored --config "$RESTORED_CONFIG" \
  --source-result "$SOURCE_RESULT"
```

When the source is 16.13 and the destination is 18.6, recovery compares
validated, enforced, local column NOT NULL declarations through the column's
nullability. PostgreSQL 18 also represents them as constraint rows with
automatic dependencies. A lost constraint still fails comparison. Dependency
labels can sort differently under different database collations. The verifier
compares the complete entries including multiplicities, independent of order,
without changing either receipt.
