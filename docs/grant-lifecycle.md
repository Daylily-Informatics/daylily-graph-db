# Meridian grants and writer handoff

**Can this writer still issue?** A provisioned writer can use its last valid
local grant while disconnected. There is no expiry, renewal timer or runtime
registry request. A holder can accept a suspension while a writer is offline.
Treat enforcement at that writer as unknown until the operator reports back.

## Which authority owns each decision?

| Decision | Authority and effect |
| --- | --- |
| Reserve or assign a SITE | Registry maintainers review the claim. An existing reserved authority must approve changes affecting it. A pending request confers no priority. Reservation alone grants no issuance. |
| Assign an APP or delegate privately | The SITE holder controls APP assignments. Hosted assignments require holder approval and an accepted registry change. A private holder may use its own approved export. Keep private identity mappings and approvals outside public records. |
| Dispute a claim | Maintainers resolve competing SITE claims with the authority concerned. Hold disputed allocations out of new assignments. A dispute alone says nothing about the last running writer. |
| Suspend or reinstate | The responsible holder records the decision. The deployment operator applies the stop or reinstatement through existing controls. A local emergency stop need not wait for registry access. |
| Transfer a continuing allocation | The holder authorizes the successor. The source and destination operators account for the complete allocator history under one recovery family. |
| Retire | The authority for the assignment retires it permanently. Preserve historical lookups and allocation history. Never reuse the assignment for an unrelated issuer. |

The hosted registry uses reviewed changes merged into its controlling branch.
The first approved, merged assignment wins. Private delegation follows the
holder's own process. The action names below describe decisions across both
processes. They do not add states to the hosted registry schema.

### What must be versioned separately?

* **Wire specification.** New version 2 profiles declare `2.0.0`. The Meridian
  public library edition `3.0.0` retains that wire specification. This TapDB
  branch pins `meridian-euid==2.1.0`. A library change alone leaves the
  [stored reader and writer bindings](identity-and-scoping.md#meridian-euids)
  unchanged. Keep the original binding for historical `1.0.1` reads.
* **Registry and policy.** The registry index format, accepted registry
  revision and holder policy revision have separate meanings. The holder
  supplies the decision reference and approved revisions. The deployment
  supplies the selected local policy and assigned-only export. The Meridian
  library enforces the exact grant and applicable reserved-site approvals.
* **Allocation.** SITE and APP define the allocation scope. The issuer token
  identifies a continuing allocator. Processes using the same native
  sequence may share its assignment. Independent writable databases require
  independent assignments, even when they run the same software. Database
  domain and tenant access remain separate.

Keep changes to the standard with the standard's maintainers. A proposed
wire change needs a declared reader contract for previously stored values,
updated library support and a reviewed prospective
[issuance transition](identity-and-scoping.md#review-an-euid-format-change).
Use the native wire-change acceptance option only for a format change.

## How does a decision reach a writer?

```mermaid
flowchart LR
    H[Holder decision] --> D[Deliver decision to operator]
    D --> A[Writer acknowledgement]
    A --> P[Provision or transition]
    A --> S[Close or quarantine]
    P --> R[Applied writer receipt]
    S --> R
    H --> V[Compare requested and applied revisions]
    R --> V
    V --> C{Writer reachable?}
    C -->|No| X[Enforcement unknown]
    C -->|Yes| Y[Report last local permission]
```

`tapdb db issuance-profile grant-record` records an acknowledgement or an
existing operator result in a new local receipt. `grant-status` compares the
latest supplied evidence with the requested decision. Both work offline.
Neither command grants privileges, opens a database connection, fences a
writer, authenticates a holder or changes a registry. Keep holder decisions,
receipts and operator results in the private deployment evidence store.
Only use authoritative inputs from the holder and owning operators.

### Decision contract

The input is one JSON object per scope and writer. The exact schema is
available as `daylily_tapdb.grants.GrantDecision.model_json_schema()`.

| Fields | Source |
| --- | --- |
| `decision_id`, `action`, `holder`, `holder_policy_revision` | Stable decision reference, requested action, holder reference and policy revision from the holder. Use a pseudonymous reference for private records. |
| `grant_source`, `registry_revision` | `public` or `private` and the exact accepted revision. An explicit `delegate` decision requires `private`. |
| `wire_version`, `site`, `app`, `allocator_id` | Declared wire version, exact SITE and APP, and a stable operator reference to the continuing allocator. |
| `writer` | Object containing `deployment_id` and `deployment_environment` plus the inventory target fields `engine_type`, `host`, `port`, `database`, `schema_name`, `config_identity`, `domain_code`, `owner_repo_name` and `server_port` when supplied. Use the absolute config path as `config_identity`. |
| `predecessor` | Required only for `transfer`. Use the complete original writer object. The successor must have a distinct deployment and target. |

Use the holder's existing references. Never derive them from an object
identifier. The deployment ID and allocator ID are operator declarations.
The native target, issuer and profile bind the applied result to that writer.
Approval tokens and credentials have no fields in the decision or receipt.

### Which result supports each action?

| Action | Required application evidence |
| --- | --- |
| `reserve`, `dispute` | Acknowledgement only. Neither permits an applied grant. |
| `assign`, `delegate`, `reinstate` | Applied writable runtime bind or role-prefix transition and matching local profile, registered APP and holder policy. A planned change or reader bind cannot establish issuance. |
| `suspend`, `retire` | Native `closed_for_relocation` or `quarantined` result for this writer. These controls affect the whole database. Record the affected assignments individually. |
| `transfer` | Applied successor bind covering every writable APP and the completed fenced relocation result for the same writer. |

A [native transition](identity-and-scoping.md#review-an-euid-format-change)
uses the old config until the reviewed apply succeeds. Update the config and
restart consumers through the existing process. The plan and applied result
retain the wire version, library version, registry revision, policy and
covered claims. A receipt records the operator's action. It cannot determine
whether a process has restarted or a later change has superseded that action.

### Trace a disconnected suspension

Use absolute paths for all file variables. Supply the exact latest writer
receipt for this allocation, even if it references an older registry revision.

```bash
tapdb --json db issuance-profile grant-status \
  --decision "$SUSPENSION" --reachability unreachable --last-applied "$ACTIVE"

tapdb --json --attribution "$ATTRIBUTION" db issuance-profile grant-record \
  --decision "$SUSPENSION" --stage acknowledged --receipt "$ACK"

tapdb --json db issuance-profile grant-status \
  --decision "$SUSPENSION" --reachability reachable \
  --acknowledgement "$ACK" --last-applied "$ACTIVE"
```

After the authorized operator has stopped the original writer using the
existing [writer controls](writer-handoff.md), record its native result.

```bash
tapdb --json --attribution "$ATTRIBUTION" db issuance-profile grant-record \
  --decision "$SUSPENSION" --stage applied \
  --native-result "$CLOSED" --receipt "$STOPPED"

tapdb --json db issuance-profile grant-status \
  --decision "$SUSPENSION" --reachability reachable --last-applied "$STOPPED"
```

| Evidence presented | Delivery | Last local state | Enforcement |
| --- | --- | --- | --- |
| Holder suspended, writer unreachable, prior grant applied | pending | permitted | unknown |
| Writer acknowledged, prior grant still applied | acknowledged | permitted | permitted |
| Writer closed and operator reported back | applied | stopped | stopped |
| Contact subsequently lost | applied | stopped | unknown |

`permitted` describes the last locally applied allocation permission. It
does not assert process health or network availability. Reachability comes
from the caller. With no applied receipt the last local state is unknown.
An explicit successful restore result alone yields `restored_non_issuing`.
Keep emergency access and recovery decisions with the existing operators.

### Trace a controlled replacement

**Which APPs will the replacement be able to issue?** The native operator
grants the writer's full profile in one transaction. Supply one distinct
holder transfer decision per writable APP, including generic, template,
lineage and every instance rule and property-selected prefix. A prefix used
by several rules needs one decision. All decisions share one predecessor,
one successor, one SITE, one wire version and one registry revision. Keep
each holder’s policy revision, decision ID and continuing allocator reference.
If any required decision is missing or suspended, leave the writer closed.

```mermaid
flowchart TD
    A[Installed version 2 issuer and compatible readers] --> B[Quarantine original writer]
    B --> C[Restore with the same recovery family]
    C --> D[Review the complete APP set and source sequences]
    E[One holder transfer decision per APP] --> D
    D --> F[Plan one successor bind]
    F --> G[Stop runtime work and close existing sessions]
    G --> H[Apply the unchanged native plan]
    H --> I[Record each APP against that result]
    I --> J[Recreate sessions and follow owner cutover]
```

1. **Establish the version 2 profile first.** Plan succession for an existing
   version 2 writer with the same continuing allocations. For a version 1
   writer, first prepare every reader for historical and new bindings. Use
   the separately approved [profile transition](identity-and-scoping.md#review-an-euid-format-change)
   on the original issuer before the final handoff. Keep its old configuration
   through transition plan and apply. A wire change requires explicit
   `--accept-euid-format-change 2.0.0` on apply. Update the configuration
   after success and complete the normal client restart. If the source is
   already fenced with a version 1 profile, leave it fenced and resolve
   the migration with its owner. A configuration edit cannot change the
   installed profile. Never use a plain runtime bind to promote that restore.
2. **Keep the old writer fenced.** Complete the [native handoff](writer-handoff.md)
   and retain the operator quarantine, final inventory and journals. An
   unreachable source or suspension request cannot establish succession.
3. **Restore the continuing writer.** Use [fenced source recovery](service-readiness.md)
   with the original family, all issued and reserved floors and an explicit
   relocation destination. Retain the full successful restore JSON including
   `plan.recovery`. Omit `--summary`. A historical copy stays isolated.
   A rehearsal confers no issuance rights.
4. **Prepare the destination.** Complete the required schema migration and
   service-owned conversion. At the registered destination config path,
   select the imported database and schema, the approved runtime principal
   and the same installed version 2 profile. Provision the holder-approved
   registry export. The restore must identify the original sequence for each
   APP. Introducing a new allocator requires a separate issuance decision.
5. **Plan once for the whole writer.** Set `TRANSFER_FILES` to a shell
   array of the absolute paths of the approved decision JSON files.
   Repeat `--decision` once per distinct APP. Supply the same files and
   completed restore result on apply. Their order is immaterial.

```bash
transfer_flags=()
for decision_file in "${TRANSFER_FILES[@]}"; do
    transfer_flags+=(--decision "$decision_file")
done
successor=(tapdb --json --config "$DESTINATION_CONFIG" db issuance-profile
           bind-successor "${transfer_flags[@]}" --restore-result "$RESTORE_RESULT"
           --receipt "$WRITER_BIND_PLAN")
"${successor[@]}"
```

6. **Review and close sessions before apply.** The native plan includes
   `successor_transfer` with the sorted APPs, complete decisions, original
   sequence names, predecessor quarantine, source contract, recovery family,
   journals and restore receipt identity. The operator compares these APPs
   and sequences with the native grants. A changed decision or restore
   requires a new plan. Stop new runtime work and close all existing
   sessions and pools for the destination principal before the authorized
   bind apply. The [database-wide TEMP change](service-readiness.md#6-verify-identities-floors-and-runtime-binding)
   leaves pre-existing sessions open.

```bash
"${successor[@]}" --apply
```

7. **Record each assignment.** Use the same applied bind result and restore
   result for every APP. For each invocation, set `TRANSFER` to that APP’s
   original decision file and `SUCCESSOR` to its own new receipt path.
   `WRITER_BIND_RESULT` is the native result beside the reviewed plan,
   with the plan’s final extension replaced by `.result.json`. If reporting
   fails, retain the native outcome and correct the reporting input without
   repeating the bind.

```bash
tapdb --json --config "$DESTINATION_CONFIG" --attribution "$ATTRIBUTION" \
  db issuance-profile grant-record --decision "$TRANSFER" --stage applied \
  --native-result "$WRITER_BIND_RESULT" --restore-result "$RESTORE_RESULT" \
  --receipt "$SUCCESSOR"

tapdb --json db issuance-profile grant-status --decision "$TRANSFER" \
  --reachability reachable --last-applied "$SUCCESSOR" \
  --restore-result "$RESTORE_RESULT"
```

8. **Recreate sessions after successful apply.** Follow the service owner’s
   cutover and acceptance procedure. Keep the predecessor quarantined.

Each transfer receipt references its original decision, native plan and
result, original sequence, recovery evidence and full APP set. A plain bind,
reader bind or unrelated transfer cannot support that receipt. The restore
operator owns floor accounting. The grant command consumes its outcome
without replaying recovery.

Python callers use `bind_successor`, `writer_grant_receipt` and `grant_status` from
`daylily_tapdb.grants`. Pass the full sequence of `GrantDecision` objects
as `bind_successor(cfg, decisions=decisions, restore_result=restore_result,
receipt_path=plan_path)`. The native operator receives a `SuccessorTransfer`
for the approved writer. For recording, pass the individual `decision`,
an explicit `Attribution` and the resolved config for positive applications.
The receipt records
the installed library at recording time. Preserve the native result for its
own operation time and version. Use the latest authoritative evidence from
each writer. The commands do no discovery or periodic monitoring.
