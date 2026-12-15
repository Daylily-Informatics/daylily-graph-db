# Retire one writer for relocation

The source operator can **close one database**, record its exact allocator
epoch and transfer control to the separately reviewed quarantine procedure.
The original data and allocator identity stay in place. External service
schemas, other databases and file storage have their own owner procedures.

Use the operator matching the source. The current command requires PostgreSQL
18.6 and, for Aurora, patch 18.6.2. For Aurora or split-owner Compose 16.13
and sole-owner local 16.16, use the [15.0.2.1.2 maintenance operator](https://github.com/Daylily-Informatics/daylily-tapdb/blob/15.0.2.1.2/docs/writer-handoff.md).
The maintenance operator acts on behalf of the
database owner. It does not change grants on individual application roles
or terminate sessions. Keep clients drained until one writer is approved.

## Inputs

Use absolute paths for all file variables. Get the catalog-complete,
family-bound source contract and the original and replacement journal roots
from [service readiness](service-readiness.md). Keep the original family
and all its evidence. Recovery cannot silently add a journal root or
reinterpret a partial inventory. Review the source database, control
database, schema, original owner, provider and planned maintenance window.

Choose exactly one provider argument array in Bash.

| Source | Set `provider` |
| --- | --- |
| Aurora | `provider=(--provider-contract "$SOURCE_PROVIDER")` |
| Split owner | `provider=(--provider-contract "$SOURCE_PROVIDER" --observer-config "$SOURCE_OBSERVER")` |
| Sole local owner | `provider=()` |

For a [split owner](community-migration-observer.md), the original administrator
can observe only through a read-only connection to the control database.
Supply that administrator's separate configuration. The owner continues to
control both owner sessions.

## Close the database

The first command is an offline review of the supplied contract. The second
requires the identical reviewed plan, authenticates both owner sessions and
uses the normal allocator fence. Keep the external journal available if the
command is interrupted.

```bash
handoff=(--source-contract "$SOURCE_CONTRACT" --control-config "$SOURCE_CONTROL"
         --receipts-dir "$SOURCE_JOURNAL" "${provider[@]}")
tapdb --config "$SOURCE_CONFIG" --json db sequences handoff \
  "${handoff[@]}" --receipt "$HANDOFF_PLAN"
```

After reviewing the plan and draining every writer of this database, apply it.

```bash
tapdb --config "$SOURCE_CONFIG" --json db sequences handoff \
  "${handoff[@]}" --apply --preflight-receipt "$HANDOFF_PLAN" --receipt "$CLOSED"
```

The `closed_for_relocation` receipt names the original `intent_receipt_id`.
Both physical sessions retire only after the handoff is journaled. This
leaves the connection gate closed. Supply that exact intent as `INTENT_ID`.

## Quarantine for the final backup

```bash
takeover=(--control-config "$SOURCE_CONTROL" --receipts-dir "$SOURCE_JOURNAL"
          --sequence-mappings "$MAPPINGS" --recovery-family "$FAMILY"
          --fence-intent-receipt-id "$INTENT_ID" "${provider[@]}")
tapdb --config "$SOURCE_CONFIG" --json db sequences reconcile \
  "${takeover[@]}" --receipt "$QUARANTINE_PLAN"
```

Review original access, retained sequence floors and the provider identity.
Applying this plan temporarily replaces the original CONNECT grants with
owner-only access, subject to the provider's administrative trust boundary.

```bash
tapdb --config "$SOURCE_CONFIG" --json db sequences reconcile \
  "${takeover[@]}" --apply --preflight-receipt "$QUARANTINE_PLAN" \
  --receipt "$QUARANTINE"
tapdb --config "$SOURCE_CONFIG" --json db identity inventory \
  --source-version "$SOURCE_VERSION" --sequence-mappings "$MAPPINGS" \
  --recovery-family "$FAMILY" --receipt "$FINAL_CONTRACT"
```

For a new, reviewed quarantine you can capture both outputs in the same
apply. Use the command below in place of the two commands above. Keep the
explicit historical source version, original family and two distinct new
absolute output paths. The takeover captures all identities and generators
together while the connection gate is closed. After successful quarantine
the CLI writes the ordinary receipt first and then the sealed source
contract. It prints a short descriptor for both files.

```bash
tapdb --config "$SOURCE_CONFIG" --json db sequences reconcile \
  "${takeover[@]}" --apply --preflight-receipt "$QUARANTINE_PLAN" \
  --receipt "$QUARANTINE" --source-version "$SOURCE_VERSION" \
  --final-inventory "$FINAL_CONTRACT"
```

A failure writing the second file leaves the completed quarantine in force.
Retain its receipt, report the output failure and keep clients stopped.
Never replay an applied takeover to regenerate an output.

Use the final contract and unchanged family for the [full backup](service-readiness.md).
Keep the source quarantined. Only the replacement may receive runtime
authority after successful recovery and explicit binding. On interruption,
resume from the last durable intent through the native reconciliation
procedure. After any replacement allocation, include its floors and
authoritative writes in a reviewed recovery before considering a reversal.
