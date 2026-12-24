# Preserve an unused reservation across a handoff

These interfaces were introduced in 20.0.2. Keep the original release,
request, journal and receipts. A service decision must authorize each use.

An advance has an **input floor** and a **next value**. Its native intent
reserves the proposed next value before commit, even when the sequence
already points there. A committed, uncalled next value remains unused.
An assigned row below it or the absence of assigned rows cannot establish
which values were consumed.

| Evidence | Acceptance condition |
| --- | --- |
| Identity | Same family and physical member. A rename requires its separate owner evidence |
| Prior allocation | One original intent and its committed result. Match the intent ID, plan, reservation, sequence name and original next value |
| Current inventory | Same definition, prefix mapping, assigned floor including null, call state and next value. Cache and increment are both one |
| Recovery journal | Its retained position equals the unused next value reserved by that exact operation |
| Normal prefixes | Every other prefix must independently satisfy the frozen-source cutoff rules |

The reviewed `reservations` object is keyed by actual sequence name.
Each entry contains `assigned_floor` (integer or null), `advance_floor`
(original plan input) and `next_value` (reserved unused position). Retain
the original native receipts. The selection identifies evidence and grants
no permission on its own.

```mermaid
flowchart TD
    A[Original committed advance] --> C[Match member, owner, definition and position]
    B[Current frozen inventory] --> C
    C -->|Missing or different| D[Hold this family for its owner]
    C -->|Matches| E[Approved first adoption or pending backup recovery]
    E --> F[Preserve the journal reservation]
    F --> G[Verify the same unused next value through binding]
```

The original input floor is used only to plan an unchanged next position
for its owner. The recovery journal keeps the full reservation. A changed
next value stops the operation before allocator changes. The backup
records `preserved_reservations` separately from consumed `euid_cutoff`
entries. `euid_next` includes both groups. Binding checks the final
positions without drawing an identifier.

## What if the prior advance left a sequence called?

Starting with 20.0.3, first adoption can preserve a reservation when the
original advance already matched the native next value. The historical
and frozen inventories must both show a called prefix. Its last value and
allocated floor must match the original advance input. The original intent
and committed result must own exactly the next number, one above that
input. The journal retains that number. The adoption plan records the
called floor and carries it through backup, allocation and binding.

Keep the explicit selection of uncalled positions unchanged. The exporter
supplies the committed advance for a called position. A higher reservation
or a changed call state stops adoption.

## First adoption at the registered path

Use this only when there is no current authority. Recover an existing
checkpoint through its owner. Freeze the original journals before export.

1. Run [the exporter](../tools/tapdb18_handoff.py) in the original 18.x
   installation with absolute `--family`, original `--config`,
   `--bound-member-receipt` and unused `--output` paths, and a named
   `--authorization`. Use the observed destination receipt containing
   the original inventory. For canonical v1, supply the original
   `--manifest` and full `--source-contract`. For reservations, supply
   `--sequence-commit` from that journal. A continuation must identify
   the same committed advance. Keep all source receipts unchanged.
2. Create the [BoundMember](../daylily_tapdb/migration19/renamed.py) selection
   with `family`, `database_oid`, `authorization`, `original_binding`,
   `upgrade`, `transition`, `inventory` and `reservations`. Supply the
   applied primary binding and the registered member's complete native
   frozen inventory. Both transition objects contain absolute `plan` and
   `result` paths. The first proves the v1 to v2 upgrade. The second changes
   only the registry revision. Preserve the role map, operator, runtime
   login, issuer, database, schema and scope.
3. With explicit attribution and the registered configuration, run
   `db migration-state adopt --handoff "$HISTORY" --state "$STATE" --bound-member "$SELECTION" --binding-plan "$PLAN"`.
   The plan reads the installed binding and current issuer. Review the
   member, history and reservations. A reviewed, separately authorized
   `--apply` creates the authority once. The first in-place migration
   selects `frozen_source` and carries those reservations.

Keep [owner renames](renamed-member-adoption.md) separate. Ordinary
`--runtime-binding` still requires the exact issuer.

## Recover an interrupted 20.0.1 backup

Use the original internal migration and frozen-source decision. This
procedure requires a committed quarantine and a pending backup interrupted
by ambiguous consumption before export. Leave the quarantine in place.

The [BackupRecovery selection](../daylily_tapdb/migration19/reservations.py)
requires `format` equal to `tapdb-preserved-backup/v1`, `original_release`
equal to `20.0.1`, the exact approved `successor_release` on the 20.0
patch line, `family`, `operation`, `generation`, `attempt`, owner
`authorization`, `prior_operation`, `prior_receipt`, `inventory` and
`reservations`. Select the preceding 19.0.1 operation's original release
intent with its committed result and the current private inventory.

Use the original migration arguments plus `--apply --reconcile-stage backup
--attempt "$ATTEMPT" --no-commit "$DECISION" --preserved-backup "$SELECTION"`.
Global `--dry-run` reviews the decision without a journal write. An
authorized reconciliation records the selection and the owning system's
no-commit decision together. It leaves the original plan, reservations,
active operation and completed quarantine intact. It does not resume work.

Resume separately with the same approved executable, original inputs and
`--apply --resume`. The successor reads the immutable recovery event.
Only the interrupted operation can use it. A later interruption requires
its own stage disposition. Never edit the original plan, replay the
quarantine, reset a sequence or activate another recovery authority.

## How can the owner resume after a successor SQL plan mismatch?

TapDB 20.0.5 covers a 20.0.1 in-place request already recovered with
20.0.2. The original quarantine, backup and allocator release must have
committed. Only the pending SQL attempt interrupted by the native
pre-execution plan mismatch qualifies. Keep the original plan, frozen
source, member, attribution, work directory and recovery authority.

1. Add `--reconcile-stage sql --attempt "$ATTEMPT" --replan-sql "$PROPOSAL"`
   to the original internal migration arguments without `--apply`. Under
   the existing writer controls, TapDB reads the installed ledger and
   writes a separate immutable proposal at the specified absolute path.
   The pending attempt remains unchanged.
2. Review the release, pending migrations and indexes in `sql` alongside
   the original plan and committed results. The owner must supply a
   separate `tapdb-no-commit/19` decision with outcome `not_started`
   and evidence for that specific attempt.
3. Record explicit approval in a new JSON object. Set `format` to
   `tapdb-sql-approval/v1`, `proposal` to the absolute proposal path and
   `authorization` to the owner's decision reference. Copy exactly the
   proposal's `family`, `operation`, `attempt`, `generation`,
   `recovery_generation`, `original_release`, `backup_release`,
   `successor_release` and complete `sql` decision.
4. Use `--apply --reconcile-stage sql --attempt "$ATTEMPT" --no-commit "$DECISION" --approved-sql "$APPROVAL"`.
   The journal records approval and makes the SQL stage eligible for
   the named successor. This action executes no SQL migration.
5. After authorization resume the original request with `--apply --resume`
   on 20.0.5. The installer still requires an exact match before executing
   any statements. Completed stages stay committed. Binding retains the
   allocator evidence from the accepted backup recovery.

If an earlier operator produced a proposal that has never been accepted,
retain it. Use a new output path and a separate decision naming 20.0.5.
An already accepted SQL selection remains bound to its original release.

## How can an owner recover an interrupted first binding?

For a 20.0.2 frozen primary adoption, version 20.0.5 can accept a handoff
only after quarantine, backup, allocator release and SQL committed. The first
binding attempt must have stopped with `InternalError` before either binding
receipt appeared. Preserve the original operation, work directory and SQL.

1. Record the owner's `tapdb-no-commit/19` decision for that binding
   attempt with `outcome` set to `not_started` and its native evidence.
2. Record a separate JSON selection with `format` set to
   `tapdb-binding-successor/v1`, the exact `family`, `operation`,
   `generation` and `attempt`, `original_release` set to `20.0.2`,
   `successor_release` set to `20.0.5` and the owner's `authorization`
   reference.
3. Use the original internal migration inputs with
   `--apply --reconcile-stage binding --attempt "$ATTEMPT" --no-commit "$DECISION" --binding-successor "$SELECTION"`.
   Reconciliation records the approved successor. It makes no access change.
4. Once authorized, use the same operator and original inputs with
   `--apply --resume`. Only binding remains eligible. Keep the deployed
   service stopped until activation is authorized.
