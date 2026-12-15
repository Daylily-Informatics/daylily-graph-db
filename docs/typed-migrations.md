# Typed in-place migrations in TapDB

[Measured migration times](../tools/db_loadtest/results/earlier-2026-12/README.md#migration-and-recovery)
separate compatibility checks, nullable-column changes and full apply.
The worker comparison used local synthetic copies. Measure the backup,
writer fence, apply and service restart separately for your own change.

Use `tapdb db schema typed-migration` to answer “does this service need a change?” before stopping it. The author supplies a versioned descriptor. TapDB checks eligibility and reports the evidence, locks and work required. The only executable change in this command adds one nullable column without a default.

| Class | When to use it | Work and outcome |
| --- | --- | --- |
| M-1 | Service already supports the installed schema | Read the catalog and migration history. A `compatible` decision ends the operation. No application-row inventory, backup, fence or apply. |
| M-2 | One additive metadata change on an eligible table | Review before closing service writers. Use a native fence, an `ACCESS EXCLUSIVE` table lock and a recovery journal. Add the column and its history marker in one transaction. No migration row verification passes. |
| M-3 | Scope estimate for a proposed single-column index | Preview only. The proposed build takes a `SHARE` lock and can read a whole table. `review-required` cannot be applied. Indexed updates, partitions and trigger effects require independent review. |
| M-4 | Historical SQL, conversions, identity, lineage, sequence or policy changes | Use [the full migration workflow](operator-migrations.md). The typed command refuses these changes. Existing drift and preservation checks remain in force. |

**Zero migration verification passes does not mean zero table reads.** M-2 still uses TapDB's native writer fence, generator inventory, floor checks and committed-state release. These operations can scan assigned identifier columns more than once on large tables. A logical backup can read all rows too. An approved Aurora point can replace that backup for an eligible change. It cannot replace allocator protection. No wall-time improvement is guaranteed.

### Read an M-2 allocator advisory in TapDB 18

Regenerate unexecuted 17.x plans under 18 and review them again. The sealed
`allocator_eligibility` section uses existing journal observations. It adds no
row inventory. Its `live_eligibility` is always `unknown` at plan time.

| `journal_status` | Operator interpretation |
| --- | --- |
| `retained-conflict` | The observed next value was at or below a retained reservation. The plan reports `review-required`. Inspect each generator's `name`, `recorded_next` and `retained_floor`. Follow the [full migration workflow](operator-migrations.md) if the conflict remains. Preserve the reservations. |
| `clear-at-observation` | The earlier observation showed no conflict. It gives no assurance about today's generators. |
| `unknown` | Journal evidence is incomplete. Inspect `unobserved_generators`. No reservation is released. |

The current floor checks before and under the writer fence decide live
eligibility. If the outcome is committed or uncertain, keep the original
journal and follow [recovery](backup-and-recovery.md). Never rerun the
migration to recreate its receipt.

```mermaid
flowchart TD
    A[Service descriptor] --> B[Operator catalog inspection]
    B -->|M-1| C[Compatible. Stop here]
    B -->|M-2| D[Review plan and recovery point]
    D --> E[Drain service writers. Keep PostgreSQL running]
    E --> F[Acquire native database fence and recheck plan]
    F --> G[Journal intent and commit column plus marker]
    G --> H[Record outcome and release through native gate]
    G -->|Outcome uncertain| I[Keep journal and reconcile. Never replay]
    B -->|M-3| J[Estimate only. Separate review]
    B -->|M-4 or unknown| K[Reject. Use full operator procedure]
```

## Author the descriptor

Pin the supported asset set at service release time. Version 1 uses an exact set. The release digest covers the expanded packaged SQL. The historical tracker records filenames and application times, so a compatibility decision cannot independently prove the original SQL bytes used years ago. Include every earlier typed asset digest in `dependencies`. The tracker stores these as `typed-` followed by the digest. Unexpected, missing or pending migration names block the decision.

This example assumes a service already owns a plain `extra_notes` table with a `label text` column. Set `SERVICE_REPO` and `SERVICE_SCHEMA` to the exact configured owner and schema. Substitute real service capabilities when authoring your descriptor. Store the resulting JSON with the reviewed service release.

```python
import json
import os

from daylily_tapdb.identity_inventory import content_hash
from daylily_tapdb.typed_migrations import VERSION, packaged_assets

descriptor = {
    "schema_version": VERSION,
    "class": "M-1",
    "owner_repo_name": os.environ["SERVICE_REPO"],
    "schema_name": os.environ["SERVICE_SCHEMA"],
    "assets_sha256": content_hash(packaged_assets()),
    "dependencies": [],
    "requires": [{"table": "extra_notes", "column": "label", "type": "text"}],
    "operation": {},
}
print(json.dumps(descriptor, indent=2))
```

Declare at least one required column. Use PostgreSQL's displayed type name for each requirement. M-2 accepts exactly the following operation shape.

```json
{"table":"extra_notes","add_nullable":"extra_comment","type":"text"}
```

Set `class` to `M-2` and replace `operation` before calculating `content_hash(descriptor)` for the recovery approval. After a successful change, put that digest in the next descriptor's dependencies and add the new column to its requirements. Keep the service schema baseline aligned with the intended column. Typed changes do not exempt service-added objects from schema drift checks, runtime grants or [backup requirements](backup-and-recovery.md).

- Identifiers use lowercase ASCII letters, digits and underscores, begin with a letter and occupy at most 63 bytes. The new column starts with `extra_`. Allowed built-ins are `text`, `bool`, `int4`, `int8`, `timestamptz` and `uuid`.
- Tables must be owned permanent ordinary relations, outside extensions and inheritance hierarchies. Rules, enabled event triggers, nonstandard migration trackers, defaults, generated expressions, custom types and arbitrary SQL are ineligible. A data correction or identity-bearing field requires full review.
- For an M-3 estimate use `{"table":"extra_notes","preview_index":"notes_label_idx","column":"label"}`. The preview describes proposed work and never installs an index.
- `--minimum-evidence` accepts `declared` or the declared class. A different class blocks the command. To require stricter evidence, stop and review a separate full migration asset. TapDB never downgrades the descriptor, silently translates SQL or switches workflows.

## Plan without closing access

Use absolute file paths and fresh output names. Keep the operator config, point, review and journal private. Use the same target and operator for planning and execution.

```bash
tapdb --config "$TARGET_CONFIG" db schema typed-migration --dry-run \
  --descriptor "$COMPATIBILITY_DESCRIPTOR" --receipt "$DECISION"
```

M-1 needs no recovery point or control connection. Its result applies to the specified database, service, migration set and capabilities. It grants no authority for a cross-region restore, engine move, issuance change or service cutover.

## Approve recovery before M-2

Supply a JSON object with every common field below and the fields for exactly one recovery mode. M-3 estimates also require a reviewed recovery contract.

| Field | Required value |
| --- | --- |
| `target` | Canonical target from the same configured service, including config identity, domain, owner, database, host, port, schema and engine. Use the `target` object from an applicable M-1 decision or the native `validate_target` result. |
| `asset_sha256` | `content_hash(descriptor)` for the proposed change |
| `approved_by` | Service owner's approval reference or identity |
| `single_service_runbook` | Reviewed procedure for recovering only this service |
| `coverage` | `through_fence` or `account_for_writes` |
| `later_writes` | How writes are prevented through closure or how subsequent writes will be accounted for |
| `mode`, `point_id` | `logical` and the completed full backup ID, or `aurora` and the approved snapshot or point-in-time identifier |
| Logical only | `backup_receipts_dir` and `receipt_id` in the native backup journal. The successful full create receipt must match the service label and backup ID. |
| Aurora point only | `region` and `cluster_resource_id` matching the pinned provider contract |

**Aurora PostgreSQL 18.6.2.** Supply the explicit recovery family and provider contract. TapDB verifies family membership and uses the existing writer identity checks. The point, approval, temporal coverage and runbook are service-owner attestations. This command neither provisions a snapshot nor rehearses restoration. Qualify the procedure separately before adoption. If coverage is uncertain, require the full logical backup and account for later writes.

An Aurora recovery point covers the cluster. Restore into an isolated separate cluster, keep competing writers and integrations disabled, and extract only the authorized service. Preserve recovery-family membership, holds, history and sequence floors through the existing recovery workflow. Reconcile later writes and obtain the required service decision before reopening access. Never rewind a shared cluster to recover one database.

## Review and apply an M-2 change

The following commands show the Aurora inputs. For [a community control observer](community-migration-observer.md), provide its pinned community contract on both calls and add `--observer-config "$OBSERVER_CONFIG"` on apply. Include the same recovery family wherever one governs the target.

```bash
tapdb --config "$TARGET_CONFIG" db schema typed-migration --dry-run \
  --descriptor "$CHANGE_DESCRIPTOR" --recovery-point "$RECOVERY_POINT" \
  --provider-contract "$PROVIDER_CONTRACT" --recovery-family "$FAMILY" \
  --sequence-mappings "$SEQUENCE_MAPPINGS" --receipts-dir "$JOURNAL" \
  --receipt "$PREFLIGHT"
```

Review the target, operator, history, operation, recovery evidence, affected columns, locks and scans. Drain writers and jobs for the selected service only. Keep the PostgreSQL engine running. **Apply closes database access through the native fence.** Supply a separate control database on the same server.

```bash
tapdb --config "$TARGET_CONFIG" db schema typed-migration --apply \
  --descriptor "$CHANGE_DESCRIPTOR" --recovery-point "$RECOVERY_POINT" \
  --provider-contract "$PROVIDER_CONTRACT" --recovery-family "$FAMILY" \
  --sequence-mappings "$SEQUENCE_MAPPINGS" --receipts-dir "$JOURNAL" \
  --control-config "$CONTROL_CONFIG" --preflight-receipt "$PREFLIGHT" \
  --receipt "$RESULT"
```

A stale review, unsupported capability or need for allocator advancement blocks M-2. After a failure under the fence, keep the original journal and gate. Distinguish `uncommitted`, `commit uncertain` and `committed` before following [operator recovery](operator-migrations.md). Do not replay a committed or uncertain operation. The typed result links the reviewed plan, recovery receipt and fence release. An interrupted client or missing output file alone cannot determine the transaction outcome.

If publishing the final output fails after the writer fence was released, the CLI exits with code 2 and reports `typed_migration_committed_output_error`. The database change committed. Use the recovery receipt ID and release digest in the error details to locate the original journal entries. Repair the output destination without replaying the migration.

## Python callers

Use `MigrationRequest`, `plan_typed_migration` and `apply_typed_migration` from `daylily_tapdb.typed_migrations`. Plan inside an operator-owned, read-only repeatable-read transaction. Pass the verified allocator mappings on the target, and use `daylily_tapdb.backup.service.target_label(cfg)` as `service_label` for logical backups. Apply owns transaction boundaries on two transaction-free repeatable-read operator sessions. Keep both sessions and any required observer scope alive through release. The CLI delegates to these same functions.
