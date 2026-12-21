# Upgrade an existing TapDB database in place

**Keep the database and its recovery history.** Moving the applications to
another host can leave the PostgreSQL writer exactly where it is. If the
application change needs no database migration, use the
[compatibility decision](typed-migrations.md) and stop there. If the
physical database is changing, use the [transfer procedure](tapdb-19-release-notes.md#plan-and-apply).

This procedure covers the native migration CLI in TapDB 20.0.5. Follow the
selected release's procedure when its contract differs. If your deployment
has an operator that owns credentials, attribution and approvals, use that
operator to execute these steps once. The commands below describe the
underlying TapDB interface.

## Which work can we reuse?

| What the operator already has | Where to continue |
| --- | --- |
| Completed operation for the requested change | Keep its result. Proceed to the application handoff. |
| An active operation or a lost terminal response | [Recover that operation](#how-do-we-recover-an-interrupted-operation). Preserve its release and inputs. |
| An idle recovery family and a new database change | Keep the authority. Prepare a fresh operation and plan below. |
| A saved plan that was never accepted, and a new operator version | Retain the old plan as history. Prepare a new plan under the selected release and obtain a decision on that plan. |
| A legacy family that has never been adopted | [Adopt once](#when-is-a-legacy-handoff-needed). |
| An existing family whose state file cannot be found | Recover the original authority. Do not initialize, adopt again or promote a copy. |

A **family** identifies the database and its migration history across
upgrades. An **operation** identifies one change. Keep the family ID and
its single private SQLite authority on durable storage outside PostgreSQL.
Changing an application host does not require moving the operator. If the
operator must move, stop the old operator and transfer exclusive ownership
of the same volume at the same paths.

## What should be ready before downtime?

1. Select one compatible TapDB release for the operator and every direct
   consumer. Record its numeric tag and commit. A wheel installation pins
   the package version and required extras. A Git installation pins the
   release commit. Update each application's lockfile, constraints and any
   startup revision checks. A deployment manifest alone cannot update a
   dependency baked into an image.
2. Keep the current database name, physical identity, schema, tenant,
   registered configuration path, issuer, runtime role and sequence mappings
   together for each family. Reuse the provider contract and the original
   owner-approved access method. For Aurora, the target and control
   configurations must select the same pinned writer address. Use a separate
   control database and the same operator and transport.
3. Prepare the selected operator, compatible PostgreSQL client tools,
   private durable storage for the native backup and a protected credential
   handoff. Keep passwords and operator credentials out of plans, command
   lines, source control and application images.
4. Group independent families for parallel work where the owner permits it.
   Keep a separate state file, work directory, actor envelope, plan and
   credential projection per operation. Serialize operations on the same
   family. Keep shared writers and workers stopped while their databases
   are changing.

### Decide how to preserve identifiers

Use the owner's [cutoff decision](tapdb-19-release-notes.md#exact-first-euid-after-shutdown).
An exact in-place cutoff can use `"euid_cutoff": "frozen_source"` only when
the original member has stayed quiescent since the authorized shutdown.
Otherwise exact succession requires independent evidence of the final
consumed positions. Use the complete prefix mapping, including inactive
prefixes. A maximum stored ID cannot distinguish an unused reservation
from a consumed number.

**Repeat-upgrade limit in 20.0.5.** First-adoption reservations are loaded
at generation zero. On a later upgrade a quiet prefix can still have its
desired next number reserved by an earlier operation. The backup stage can
reject that position after quarantine even when planning succeeded.
If the previous handoff already shows this conflict, resolve exact
succession with the owner before the window. A recorded cutoff cannot
override the reservation. Keep the prior allocator receipt and original
authority. Never consume a number to get past the error, reset a sequence
or silently relax an exact cutoff. TapDB's ordinary forward-only mode
omits `euid_cutoff` and can allow gaps. Use it only where the owner and
deployment contract permit that choice.

## How do we run a new in-place upgrade?

Use absolute paths supplied by the operator. For a **new** change, use a
fresh canonical operation UUID in the authenticated attribution envelope,
a fresh private work directory, a new request and an unused plan path.
Keep that envelope and those inputs for every step of this operation.

| Shell variable | Supplied value |
| --- | --- |
| `TAPDB` | Absolute path to the selected release's CLI executable |
| `TARGET` | Existing registered TapDB configuration with the approved operator projection |
| `STATE`, `FAMILY` | Existing authority file and assigned family UUID |
| `ACTOR`, `OPERATION` | Attribution JSON file and the exact operation UUID in it |
| `REQUEST`, `PLAN` | Native request JSON path and the path for the saved plan |

Use the [native request contract](tapdb-19-release-notes.md#plan-and-apply).
Set `family`, `work`, `sequence_mappings`, `target` and `"source": null`.
The target contains `control_config`, `provider_contract` and
`observer_config`. Use JSON null for inapplicable controls. Include the
selected cutoff when required. Supply `applied_issuer_transition` only
for a [previously applied registry revision](tapdb-19-release-notes.md#recognize-a-registry-revision-already-applied-to-the-active-member)
that the idle authority still needs to recognize.

**Plan.** In Bash, keep the common arguments in one array. Run the first
block alone. A global `--dry-run` would omit the saved plan.

```bash
migration=(
  "$TAPDB" --config "$TARGET" --attribution "$ACTOR" --json
  db migrate --internal-update-only
  --request "$REQUEST" --state "$STATE" --plan "$PLAN"
)
"${migration[@]}"
```

Review the operation, generation, member, release, SQL and indexes,
issuer, reserved positions, stages and `requires_acceptance` with the
owner. Preserve the resulting decision with the plan. If a new release
is selected before acceptance, regenerate the plan. Never edit its version.

**Apply.** Once the owner approves this operation, quiesce all writers,
workers and automation and retain exclusive operator control. For
`frozen_source`, maintain the earlier shutdown continuously.

```bash
"${migration[@]}" --apply
```

```mermaid
flowchart LR
  Q[Restrict access] --> B[Back up the primary]
  B --> A[Preserve allocator positions]
  A --> S[Apply planned SQL]
  S -->|Same issuer| R[Bind runtime role]
  S -->|Issuer change| I[Review issuance plan]
  I -->|Authorized| T[Apply issuer change]
  T --> R
  R --> C[Completed]
```

The in-place path skips export to a new database and import. TapDB owns
the backup and stage receipts. Use the command's completion result.
`awaiting_approval` and exit 3 mean the issuer decision is still open.
Only after approval for the exact specification, resume with
`--apply --resume --accept-euid-format-change "$SPEC"`, where `SPEC` is the
approved value in the issuer plan.

## How do we recover an interrupted operation?

If the result is unknown, recover the saved native result or read the
journal without connecting to PostgreSQL. If the operation ID is unknown,
omit `--operation "$OPERATION"` to identify the family's active operation.
A successful terminal result needs no second status query.

```bash
"$TAPDB" --attribution "$ACTOR" --json db migration-state status \
  --state "$STATE" --family "$FAMILY" --operation "$OPERATION"
```

Use `operation.status`, `operation.stage`, `operation.attempt` and the
events for that exact operation. Retain the original request, plan, actor,
paths and writer controls. Reconstruct the Bash array from those same
inputs if the shell was lost.

| Disposition | Owner action |
| --- | --- |
| `completed` | Record completion. Do not submit again. |
| `ready`, or an approved successor's recovery-ready state | Resume the same operation on its selected executable with `"${migration[@]}" --apply --resume`. Committed stages are skipped. Honor any pending issuance decision. |
| `pending` issuance or binding with a matching native applied result | Reconcile the exact stage and attempt using the result. |
| `pending` with a proven rollback or a proven unstarted attempt | Resolve any native fence or allocator operation first. Use the owner's [no-commit decision](tapdb-19-release-notes.md#recovery) for that attempt. |
| Unknown commit outcome | Leave it pending. A lost connection, error text or missing receipt alone cannot establish rollback. |

For a matching native issuance or binding result, set `STAGE` and `ATTEMPT`
from the pending operation. For a supported no-commit decision, append
`--no-commit "$DECISION"` with the absolute path to the owner's protected
decision instead of claiming a result.

```bash
"${migration[@]}" --apply --reconcile-stage "$STAGE" --attempt "$ATTEMPT"
```

A `reconciled` result records the disposition. Resume separately when
authorized. A different binary cannot take over an accepted plan unless
the operator supports that exact recovery.

### Which failures have a version-specific recovery?

| Evidence from the interrupted operation | Supported path in 20.0.5 |
| --- | --- |
| 20.0.1 backup stopped before export with a provable unused reservation | [Select the preserved reservation](preserved-reservations.md#recover-an-interrupted-2001-backup). Keep the quarantine. |
| The 20.0.1 operation recovered on 20.0.2, then stopped before SQL because the installed plan changed | [Prepare a separate SQL proposal](preserved-reservations.md#how-can-the-owner-resume-after-a-successor-sql-plan-mismatch). Obtain the no-start decision and approval for that proposal. Keep the committed backup and allocators. |
| First binding on 20.0.2 failed before producing either binding receipt, after SQL committed | [Review eligibility for a binding successor](preserved-reservations.md#how-can-an-owner-recover-an-interrupted-first-binding). Preserve the read-only historical reference policy and forced row security. Resume only binding. |

These paths have specific eligibility rules. Never copy another family's
operation ID, generation, attempt or approval. Do not replay SQL to repair
a later binding or grant broader rights to bypass a rejected policy.

## When is a legacy handoff needed?

Use the [outgoing exporter](tapdb-19-release-notes.md#existing-families)
only for a legacy family without a newer authority. Retain the outgoing
operator, frozen journals, member and allocator receipts, issuer transitions,
manifest and source contract. Collect authorized file exports ahead of the
window where the original history is already frozen. Transfer them privately.

Choose the [registered primary](preserved-reservations.md#first-adoption-at-the-registered-path)
or [renamed member](renamed-member-adoption.md) procedure that matches the
recorded history. Preserve the original order of name, control, issuer and
record changes. Save and review the adoption plan, then apply the approved
adoption once. Adoption registers the primary. It leaves the database
upgrade for a separate migration plan and decision.

## What should the next operator receive?

Keep one private record per family with the following information.

- The state path and custodian, family and physical member, registered
  configuration identity, sequence mappings, issuer and cutoff decision.
- The operation UUID, release and executable, actor, request, saved plan,
  approval references, backup, allocator and binding receipt locations.
- The native completion result or, if interrupted, the last committed stage,
  pending stage and attempt, evidence path, and next authorized action.
- Each consuming application's source revision, TapDB pin and final image.
  Record application start, worker and traffic changes and acceptance
  separately. Binding restores the selected runtime's database access.
  Other logins may remain isolated.

On the next release, start with that record. Keep credentials in their
approved store and keep operational records out of the public repository.
