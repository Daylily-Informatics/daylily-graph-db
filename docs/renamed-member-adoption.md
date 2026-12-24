# Adopt a renamed recovery member

Use this procedure once for a frozen 18.x family that completed a canonical
v1 to v2 upgrade, an in-place owner rename and a registry revision before
its first adoption. The new operator must include `--renamed-member`.
TapDB 20.0.1 and earlier do not implement this procedure.

If a recovery authority already exists, recover that authority. An unavailable
checkpoint, a pending operation or an unproven rename stops this procedure.
For an unchanged issuer with only a registered path change, use the existing
`--runtime-binding` procedure.

## What establishes continuity?

```mermaid
flowchart LR
    A[Original family and terminal journals] --> B[Archived v1 member]
    C[Manifest and full source contract] --> B
    B --> D[Applied binding and v2 upgrade]
    D --> E[Committed name and control changes]
    E --> F[Applied registry revision]
    F --> R[Committed record changes]
    R --> G[Compare frozen inventory and installed runtime scope]
    G --> H[Review adoption plan]
    H --> I[One recovery authority with both identities]
```

The database OID, Aurora cluster, writer address, port, operator, domain
and tenant must agree. One instance role key can change spelling. Its
prefix, all other allocator assignments and the v2 site must survive.
The current principal must already hold the registered single-tenant scope.
Neither planning nor adoption changes PostgreSQL, grants access, issues
identifiers, runs a migration or releases a writer.

## Export the prior member

Freeze the original family under the outgoing operator. Supply absolute
paths and an explicit handoff authorization. Run
[the exporter](../tools/tapdb18_handoff.py) with the outgoing 18.x Python
environment. Use `--family`, the original exact `--config`, `--manifest`,
`--source-contract`, `--authorization` and a new `--output`. Select
`--renamed-member-receipt` in place of `--inventory`. The selected original
family receipt must contain the archived member's single sequence inventory.
The exporter retains the source contract at the family origin and the
observed destination in the terminal journal. Preserve the original files.

This export uses `tapdb-rename-history/v1`. Ordinary adoption refuses it.
Keep the post-rename frozen native sequence inventory separately. Supply
the complete inventory of the registered configuration, including all prior
generator definitions. If any next value belongs to a previously committed
reservation, supply the original `--sequence-commit` to the exporter.
See [Preserve an unused reservation](preserved-reservations.md). No generator
is advanced by adoption.

## Review and apply

The [native API](../daylily_tapdb/migration19/renamed.py) accepts a
`RenamedMember` selection. Use absolute paths for all artifacts. Do not
include credentials in the selection.

| Field | Required evidence |
| --- | --- |
| `family`, `database_oid` | Original canonical family UUID and retained integer database OID |
| `authorization`, `operation_id` | Owner decision reference and UUID of the committed record rename |
| `previous_role`, `renamed_role` | The exact old and new instance role keys |
| `original_binding` | Applied original runtime principal result |
| `upgrade`, `transition` | Two objects with `plan` and `result` paths. Supply the original format upgrade first and the post-rename registry change second |
| `names` | Committed owner receipt listing the renamed database in `databases` |
| `controls` | Committed owner receipt with `login`, `identity_bindings` and `prior_registry` |
| `records` | Committed owner receipt with `operation_id` and `updated` counts for templates, instances and lineage |
| `inventory` | Frozen native sequence inventory for the renamed database and registered identity |
| `reservations` | Reviewed entries keyed by generator. Supply an empty object only if none need preservation |

Each owner receipt has the corresponding `operation` name, `status` of
`committed` and an offset-aware `at` timestamp. The application owner binds
these receipts to the specific approved change. TapDB checks their order,
both native issuer pairs and the installed physical, tenant and issuer bindings.

With the registered operator configuration and attribution, run
`db migration-state adopt --handoff "$HISTORY" --state "$STATE" --renamed-member "$SELECTION" --rename-plan "$PLAN"`.
Use a new private plan path and an unused state path. The command reads the
installed scope in a read-only transaction and writes the review plan.
Global `--dry-run` suppresses plan publication. Review the original and
current member, issuer, approval and retained floors before adoption.

After separate approval, repeat the same selection with `--apply`. The
operator requires the reviewed plan to match and creates the local authority
once. Its generation-zero event preserves the journal positions, both
members, original roles, transition references and owner receipts.
Each generator retains its greatest observed or reserved floor. A changed
input stops adoption. If creation was interrupted, retain the file and
resolve the original operation with its owner. Never initialize another copy.
