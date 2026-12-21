# TapDB 19.1.0 migration and recovery guide

For the behavior of the released 19.1.1 operator, use the
[tagged 19.1.1 guide](https://github.com/Daylily-Informatics/daylily-tapdb/blob/19.1.1/docs/tapdb-19-release-notes.md).
The service writer section below describes the transition to
[TapDB 20.0.0](tapdb-20-release-notes.md). The recovery format retains
its version 19 identity.

## Adopting 19.1.0

Update callers that instantiate superseded templates, including nested
layouts. [Creation requires the highest version](template-authoring.md#creating-instances)
and that version must be active. Pinning an older code or EUID fails.
Read and replay paths preserve prior records. The recovery format stays at 19.

For an existing database, plan `db migrate --internal-update-only` with the
target configuration and recovery state as described below. A full move
also installs the new SQL. A transfer that skips the internal update needs
the source to have the current SQL already.

### Service writer references

TapDB 20.0.0 supersedes the separate reference enrollment used by
19.1.1. Upgrade the operator and installed SQL together. Review
which tenant logins already have instance INSERT for an issuer with the
canonical global reference template. Those writers can register references,
including writers with no previous enrollment. Readers remain read-only.

On an existing installation the forward migration preserves old approvals
in place with operator-only read access. An explicit revocation stops the
transaction and identifies the affected login. Resolve that restriction
with the owner under the previous release before retrying. A fresh schema
has no reference enrollment table. Template changes never update a role.

Use the normal binding receipt when provisioning or restoring a writer.
The separate `db schema migrate` path still needs the reviewed runtime
binding. A failed binding leaves prior committed stages in place. Use the
recovery procedure below. Keep historical migration and grant receipts.
A package installation alone does not change a running database.

New object references require template `3.0` and an explicitly declared target
EUID specification of `2.0.0`. Existing `2.0` references remain available.
See [the reference contract](external-references-and-federation.md#public-lifecycle-api).

## Earlier changes in the 19 series

Version 19.0.5 accepts up to 2,048 characters of assertion provenance in
the external reference writer, persisted reader and DAG v2 export. Existing
assertions keep their original values and timestamps. This patch needs no
schema migration or new database grants on 19.0.4.

Version 19.0.3 restores the [read-only graph browser](graph-browser.md)
and the four packaged assets that embedded hosts load from the wheel.
The 19.0.1 schema, issuer and recovery format are unchanged.

Version 19.0.2 sets the Cognito minimum to 4.1.0 for the `cli` and `gui`
extras. It leaves the 19.0.1 schema, issuer and recovery format unchanged.

Version 19.0.1 adds an explicit path handoff for a restored service whose
runtime was bound at a different config identity from the restore operator.
When adopting, use the registered operator projection as the global
`--config`, with the outgoing profile still selected. Supply the original
applied principal result to `db migration-state adopt --runtime-binding
"$BIND_RESULT"`. Keep the outgoing endpoint, role, tenant scope, owner,
issuer and physical database fixed. The checkpoint retains both paths and
the binding decision. Do not use this option to change servers or add a
writer. Existing 19.0.0 checkpoints retain their format and authority.

Use `tapdb db migrate` for an ordinary service move or to update a restored
database in place. The selected target configuration declares the approved
issuance profile. The operator must still accept a format change. Existing
identifiers, stored issuance facts, lineage, audit history and soft deletions
stay with the original rows.

| Selection | Transfer | Internal SQL and issuer | Last step |
| --- | --- | --- | --- |
| Default | Export and import | Update | Bind the selected runtime |
| `--internal-update-only` | No import or move. Take a recovery dump in place. | Update | Bind the selected runtime |
| `--skip-internal-update` | Export and import | Retain source SQL and issuer | Bind the retained profile |

The two flags are mutually exclusive. All modes require the PostgreSQL
operator and writer controls. An archive restore by itself makes no release
or issuance claim. Application startup, session renewal and service acceptance
belong to the caller.

```mermaid
flowchart TD
    P[Review plan while live] --> Q[Stop clients and isolate writers]
    Q -->|Move| D[Snapshot and pg_dump]
    D --> F[Keep source closed]
    F --> I[pg_restore in one transaction]
    Q -->|In place| B[Recovery dump]
    I --> A[Reserve and advance generators]
    B --> A
    A -->|Update| S[Install release SQL]
    A -->|Transfer only| R[Bind runtime]
    S -->|Same profile| R
    S -->|Changed profile| T[Plan issuance transition]
    T -->|Accept new format when required| U[Activate future issuance]
    U --> R
    R --> C[Migration complete]
    J[(External family state)] --- Q
    J --- A
    J --- C
```

## Version boundary

The supported starting point is a native installation with the recorded
December 13 versioned Meridian issuance migration. Finish older data and
history transformations with the outgoing operator. The installed tenant
identity supersession introduced in 15.0.2.1.3 remains recognized. Finish or
reconcile pending 18.x operations before handoff. Keep their exact operator,
archives and receipts for historical recovery. Version 19 retires the
`db migration-run` command list, its Python runner and its run plans.

Each recovery family has one authoritative SQLite file on durable, private
storage outside both PostgreSQL databases. Only the authorized operator may
write this file and the operation directories. Use local filesystem locking.
On a host change, stop the old operator, transfer exclusive ownership of
the same durable volume and mount it at the same paths. Never activate a
second copy or promote a stale snapshot to authority. A missing checkpoint
requires recovery of the actual authority. Do not initialize over a lost one.

### Existing families

For a historical member renamed in place before its first adoption, see
[Adopt a renamed recovery member](renamed-member-adoption.md). That path
requires separate owner evidence. It is unavailable in the 19.x releases.
For a primary with an unchanged database, schema and login that completed
both issuer transitions, see [Registered primary adoption and preserved
reservations](preserved-reservations.md).

1. Freeze every legacy journal writer. Select the full family descriptor and
   the last authorized physical member. Finalize its sequence inventory under
   the outgoing controls. Retain the originals read-only.
2. Run the [one-time exporter](https://github.com/Daylily-Informatics/daylily-tapdb/blob/19.0.0/tools/tapdb18_handoff.py)
   with the outgoing **18.x** Python environment. Supply absolute paths for
   `--family`, `--config`, `--inventory` (the native sequence inventory) and a
   new `--output`, plus `--authorization` identifying the handoff decision.
   For canonical v1 supply the matching `--manifest` and full
   `--source-contract`. The original operator resolves any shared core roles
   from the protected source evidence. This conversion can be expensive.
3. With the 19 operator, use `db migration-state adopt --handoff "$HANDOFF"
   --state "$STATE" --apply` with the same authorization scope. Adopt each
   family once. The export contains final journal positions, known members,
   resolved historical roles, issuer, portable generator definitions and
   maximum observed or reserved values. The new operator never reads the
   original journals.

For a **new** 19 installation with no earlier writers, before first launch
use `db migration-state init --family "$FAMILY" --state "$STATE"
--sequence-mappings "$MAPPINGS" --first-writer-authorization "$AUTHORIZATION"
--apply`. The family is a new canonical UUID. The mapping file is an explicit
JSON object. This command cannot recover a prior allocation history.

## Plan and apply

Use the global `--config` for the destination and `--attribution` for an
authorized operator envelope. Use a new canonical UUID for its operation ID.
Keep the same envelope for the entire operation. Keep all files at explicit
absolute paths, including a private, durable work directory for dumps and
native receipts. PostgreSQL custom archives contain service data. Apply the
service's storage, encryption, access and retention requirements.

The request has five required keys. The following is a transfer example.
Replace the family value with its assigned UUID and paths with the selected
operator files. Provider contracts and observer configurations are required
where the existing native fence requires them. Use JSON null for each
inapplicable setting. Aurora requires the same pinned host address in each
database and its control configuration.

```json
{
  "family": "<family UUID>",
  "work": "/srv/tapdb/migration/work",
  "sequence_mappings": {},
  "target": {
    "control_config": "/srv/tapdb/migration/target-control.yaml",
    "provider_contract": "/srv/tapdb/migration/target-provider.json",
    "observer_config": null
  },
  "source": {
    "config": "/srv/tapdb/migration/source.yaml",
    "control_config": "/srv/tapdb/migration/source-control.yaml",
    "provider_contract": "/srv/tapdb/migration/source-provider.json",
    "observer_config": null
  }
}
```

For an in-place update use `"source": null` and `--internal-update-only`
on every invocation. Keep the active member's physical identity and config
path. Stage the approved target profile at that identity while controlling
application restarts. An unchanged v1 configuration continues to request
three-hyphen issuance. Use an authorized v2 profile with specification
2.0.0 for two-hyphen issuance. The operator takes the exact previous profile
from the checkpoint for the native transition.

For transfers, use separate dedicated databases. Provision the destination
without the service schema. Preserve the schema name, client, logical
database, domain, issuer owner, operator role and sequence mappings.
Provision the required PostgreSQL roles and credentials, including the
selected runtime login. A previously bound login requires its original
immutable scope, including the configuration identity. A different scope
requires a separate authorized login. Each control database must be on the
same server as its endpoint and separate from that endpoint.

### Recognize a registry revision already applied to the active member

Use this option only with an operator that supports
`applied_issuer_transition`. TapDB 20.0.0 and earlier do not support it.
It covers a standalone Meridian 2 registry revision change after the last
checkpoint. The family must be idle. A pending migration still requires
the recorded operation, stage and attempt.

Keep the existing family, state file, registered configuration, runtime
binding and physical database. Select `--internal-update-only` and
`"source": null`. Add the following field to the usual migration request.
Replace the example generation with the idle generation from
`db migration-state status`. Supply both original absolute paths.

```json
{
  "applied_issuer_transition": {
    "plan": "/srv/tapdb/issuance/transition.json",
    "result": "/srv/tapdb/issuance/transition.result.json",
    "generation": 13
  }
}
```

| Step | What the operator does |
| --- | --- |
| Plan | Reads the original plan and applied result. Matches the earlier profile to the checkpoint and the new profile to the installed issuer, runtime scope and core allocator bindings. Leaves the generation and all counters unchanged. |
| Review | Inspect `applied_issuer_transition` for both paths, both native digests, generation, application time, `previous_profile` and `new_profile`. Only `registry_revision` may differ. The installed profile becomes `previous_issuer` for the requested migration. A separate change to `target_issuer` retains its usual stages and approvals. |
| Authorized apply | Records recognition and accepts the migration in the same journal transaction. The ordinary acceptance event advances the generation once. Recognition leaves the original receipts, history, member and allocator positions intact. Normal migration stages then proceed. |
| Resume or reconcile | Keep both files, the original request including its input generation, the reviewed migration plan and the same operation ID. TapDB matches the recorded evidence without repeating the transition. |

If either receipt is unavailable or the binding differs, stop for owner
review. Do not recreate the family, edit the journal or replay the issuer
change. Omit the field entirely for ordinary migrations.

### Exact first EUID after shutdown

For a cutover that requires the first draw from every existing prefix
sequence to be exactly the last consumed value plus one, quiesce the source
first. Select one of two explicit values for `euid_cutoff` on the request.

For an in-place update, an owner who has kept the original member frozen
since shutdown can select `"frozen_source"`. The backup stage records the
positions from its existing inventory. The allocator stage uses that
record on every attempt, including resume. A current snapshot alone cannot
establish that a writer stayed stopped. Do not select this mode for a copy.

For a recorded cutoff or transfer, provide an object with each exact
source sequence name as a key and its
final positive integer as the value. Use JSON `null` for an unused sequence
to retain its native starting value. Include every prefix generator, including
shared and inactive prefixes. Exclude table-owned BIGINT UID sequences.
Omitting the field preserves the usual safe forward-only migration.

Keep the same cutoff for plan, apply, recovery and resume. TapDB uses the
existing backup or export inventory and the allocator stage's inventory.
Automatic capture accepts only a called, uncached sequence at or above
the assigned floor, or a never-called sequence at its configured start with
no assignments. For ambiguous evidence, obtain an independent recorded
cutoff before proceeding. A row maximum alone cannot prove consumption.
Before completing binding, including reconciliation, the operator verifies
each recorded next position again without drawing an identifier. A missing
or unexpected prefix generator, nonunit increment, conflicting evidence,
or a position or reservation requiring a larger next value stops the
operation. Do not lower a sequence or discard a recovery reservation.
An issuer change cannot introduce an unlisted allocator in this mode.

The backup or export and allocator results include `euid_cutoff`, `euid_next`
and `euid_evidence` for each prefix. These describe the next available numeric
draw without issuing an identifier. Keep other writers stopped until handoff.
A failed or rolled-back first write can consume that draw. Existing pending
attempts still require the recovery procedure below.

### Run the selected migration

```bash
tapdb --config "$TARGET" --attribution "$ACTOR" db migrate \
  --request "$REQUEST" --state "$STATE" --plan "$PLAN"
```

Review the physical members, release, SQL actions, registered profile,
mode and required consent. The plan path must be new. Global `--dry-run`
returns a preview without publishing the file. Before apply, quiesce all
application, worker and automation sessions and secure the maintenance
window. Exclusive control of the database owner login is required. The
operator retains the original connection ACL as recovery evidence, restricts
customer connections to the operator and grants the selected runtime access
at binding. Other logins stay isolated. A moved source remains closed.

```bash
tapdb --config "$TARGET" --attribution "$ACTOR" db migrate \
  --request "$REQUEST" --state "$STATE" --plan "$PLAN" --apply
```

Stage start and commit events go to standard error. A format change returns
`awaiting_approval` and exit 3. Review the named native plan and compatibility
of all readers. After receiving approval for that specific target, resume
with the required specification. A declined or outstanding decision leaves
the run incomplete and the target quarantined.

```bash
tapdb --config "$TARGET" --attribution "$ACTOR" db migrate \
  --request "$REQUEST" --state "$STATE" --plan "$PLAN" --apply --resume \
  --accept-euid-format-change 2.0.0
```

The completion result reports the selected mode, transfer, SQL, previous
and effective issuer evidence, runtime scope and per-stage elapsed seconds.
Only a completed apply establishes migration success. A successful plan,
transfer or SQL operation describes that step alone.

## Recovery

Use `db migration-state status --family "$FAMILY" --state "$STATE"` for the
current checkpoint. Add `--operation "$OPERATION"` for the exact plan and
events. No PostgreSQL connection is required. A ready operation resumes with
the same plan, request, selection and `--apply --resume`. Completed stages
are skipped. Unresolved attempts remain pending. Never repeat an import
to finish a later stage.

For a pending issuance or binding with an existing native result, use the
same migration command with `--apply --reconcile-stage "$STAGE" --attempt
"$ATTEMPT"` in place of resume. The operator consumes its matching result.
If the owning system established that the attempt never started or rolled
back, supply `--no-commit "$DECISION"` to that reconciliation. Its protected
JSON must include `format` equal to `tapdb-no-commit/19`, the exact
`operation`, `family`, `stage`, integer `attempt`, actor subject as
`operator`, plan members `active_member` as `source` and `destination`
as `target`, an absolute `native_evidence` file path and `outcome` of
`not_started` or `rolled_back`. This is an operator decision. A client
error alone does not determine database rollback. Resolve any native fence or
allocator attempt with its original operator and attempt directory first.
An uncertain commit with no supported result must remain held for explicit
recovery. Reservations survive interrupted and rolled-back attempts.

## Evidence and release authoring

The ordinary transfer uses the operator-visible snapshot and PostgreSQL
command results. It does not build a Python copy or digest of every field.
Look up past identifiers, subject references and individual field values in
the live or explicitly restored database. The current family row holds live
generator limits and membership. Indexed operation records hold command
outcomes. Each commit publishes a checkpoint and a short event atomically.
Native fence journals are private to a single attempt. Increasing the number
of closed operations adds no historical receipt reads or directory walks
to the next operation. This design places no retention limit on the archive.

A new release or changed expanded SQL include schedules the managed runtime
bundle. It shares allocator SQL, scope policies, runtime authorization,
reference access and trigger definitions with fresh installations. The six
singleton and history indexes are selected by installed definition and
readiness, including same-name replacements. Add forward SQL for changes to
other indexes, tables, constraints or removed objects. Keep one-time data
changes separate from repeatable SQL. A change to stored values needs its
own release-specific transformation contract. The standalone `db schema
migrate` and historical backup tools retain their distinct evidence rules.

The Python operator interface is `daylily_tapdb.migration19`. Use
`Endpoint`, `journal`, `Migration.prepare`, `Migration.run` and
`Migration.reconcile` with the same explicit controls and attribution as the
CLI. These are privileged operator calls. No GUI session is involved.
