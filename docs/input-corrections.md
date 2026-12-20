# How do you replace a disputed input without erasing history?

A service discovers that an analysis used a different file. Both files are
real. The service needs to withdraw one assertion, record the replacement
and explain why its current answer changed. The original consumer and later
uses of its output remain part of the record.

**FIG-1 / Which evidence changes for the next consumer?**

~~~mermaid
flowchart LR
    A[Earlier input] -. withdrawn .-> B[Analysis]
    C[Corrected input] -->|consumed_input| B
    B -->|produced| D[Result]
    D -->|consumed_input| E[Next analysis]
    F[Owner decision] -. evidence .-> G[Correction receipt]
    G -. revision evidence .-> A
    G -. revision evidence .-> C
~~~

Solid arrows denote current lineage. Dotted arrows show historical or
receipt evidence. Correcting the first analysis changes the current path
from the next analysis back to its origin. It does not show that an
already issued report is valid, that a rerun occurred or that an approval
carried over. The owner decides the operational consequence.

## What exactly does the writer accept?

Mount `corrections_router(context_dependency=...)` from
`daylily_tapdb.web` through the [headless API](api-host.md). The host supplies
a [CorrectionContext](../daylily_tapdb/web/corrections.py) for the current
caller. The owner registers an [InputRule](../daylily_tapdb/services/assertion_corrections.py)
with the exact owner, installed [semantic registry](semantic-queries.md),
native predicate name and maximum inputs. The command takes its rule
version from that registry. Input and consumer templates follow the
predicate's physical direction. For example, an owner can bind its
consumer-to-input query to the same assertions the correction will write.

~~~python
from daylily_tapdb.services.assertion_corrections import InputRule

rule = InputRule(
    owner=owner_repo_name, registry=registry, predicate="uses", max_inputs=1,
)
~~~

The named predicate requires direct native rules with one consistent
physical direction. For a `child_to_parent` read the consumer is the
source role and its input is the target. The input remains the stored
parent. An explicit `max_inputs=None` permits distinct multiple inputs.
Version the registry when changing roles, labels or meaning.

The [shared selector](../daylily_tapdb/semantics/selection.py) restricts
membership to active, undeleted lineage in this domain, owner and tenant,
with live endpoints matching both roles. Only registered relationship,
lineage-version and writer-contract combinations count. Governed
assertions also require matching metadata type and active edge state.
All matching bindings of this predicate share its cardinality limit.
Do not place unrelated input slots under one predicate.

Register each accepted historical writer label explicitly. For every
governed relationship and lineage version also register `TAPDB_V0`.
A replacement preserves the native relationship and exact lineage version.
The earlier label remains on the withdrawn assertion. The current governed
writer issues `TAPDB_V0`. Unannotated ordinary inputs stay unannotated.
A missing current writer at the same version fails registration. An
annotated relationship outside the supported governed vocabulary requires
its own writer.

The host supplies `session_for(operation_id, reason)` to bind the authenticated
actor, operation and correction reason to a tenant-scoped write transaction.
It commits on normal return and rolls back on error. Native history adoption
must be active. `authorize(session, request)` must approve all four subjects,
the proposed replacement, each evidence record and revision, and receipt
visibility, including on retry. For a fresh mutation the callback evaluates
the locked records. On replay it authorizes the original decision and
receipt even though the original input has since been withdrawn. An
installed or explicitly provided owner validator
enforces the business transition for the withdrawal and new assertion.
These decisions remain with the host. Database visibility alone cannot
approve a correction.

Use `POST /api/corrections/v1/replace-input`. The Python equivalent is
`replace_input(session, request, rule=..., authorize=..., owner_validators=...)`.
Supply these fields using identities and revisions from the authorized read.

| Field | Required evidence |
| --- | --- |
| `operation_id`, `reason`, `rule_version` | One exact operation identity, the recorded decision reason and the installed owner rule version |
| `assertion` | Disputed lineage with `euid` and `revision` |
| `previous`, `replacement`, `consumer` | Three distinct native instances, each with `euid` and `revision` |
| `evidence` | Nonempty list of distinct supporting objects, each with its observed `euid` and `revision`. Bare EUIDs are rejected. |

The writer locks subjects and supporting objects in the same deterministic
order used by native history. It checks observed revisions, the prior
endpoints and the active typed input set, then rejects
duplicate parents, an already active replacement or excess cardinality.
A single transaction retires the old edge and inserts the replacement.
A rejected insert or validator rolls back both changes. No endpoint gets
rewritten. For governed v0 labels the writer records the owner, evidence,
roles, correlation and prior assertion. The native correction receipt
retains the old and new assertion IDs and revisions, the lineage version,
the prior and current writer labels and each evidence revision in
`evidence_refs`. A later edit of the supporting decision cannot change
which revision the owner authorized.

| Situation | Outcome |
| --- | --- |
| Lost response after commit | Repeat the original authorized command. The same receipt returns with `replayed=true`. |
| Same operation with different evidence or actor | Reject reuse of the operation identity. |
| Another correction wins | The stale revision or withdrawn edge returns HTTP 409. Review the current evidence before proposing another operation. |
| Supporting evidence changed or was withdrawn | HTTP 409. Review the current decision and obtain its authorized revision before proposing a correction. |
| Receipt template is ineligible | HTTP 409 with `X-TapDB-Error: template_version`. The transaction rolls back the withdrawal and replacement together. |
| Caller lacks access | Reject the request. Expose no alternative path through the hidden endpoint. |
| Only withdrawal is justified | Use the existing `plan-correction` and `apply-correction` history operations with the registered validator. |
| Earlier evidence is missing | Preserve that gap. A present-day explanation cannot recover an unobserved historical state. |

Use the history `boundary` operation before the disputed change and
`object-at` or `graph-at` at that boundary for an as-of view. The
[semantic API](semantic-queries.md) recomputes the current explanation.
When two independent paths support a conclusion, withdrawing one changes
the witness. Removing the last visible path withdraws that conclusion
within the covered scope. See the [case sources](../tests/test_ingestion_service.py)
and [independent support example](../tests/test_semantic_queries.py).
A host must apply its cardinality policy on every writer of that label.
The generic lineage primitive cannot infer application-specific exclusivity.

## What would an equally constrained SQL implementation do?

Use a purpose-built `analysis_input` association table with a primary key,
tenant and owner, foreign keys to the file and analysis, role, assertion
revision, source evidence and withdrawal state. Include the scope in both
foreign keys. Retain the immutable decision, assertion history and receipt
in the same transaction. Apply the same row policies, attribution and
transaction snapshots as the graph implementation.

~~~sql
CREATE UNIQUE INDEX one_live_input_pair
    ON analysis_input (tenant_id, owner_id, analysis_id, role, file_id)
    WHERE withdrawn_at IS NULL;

CREATE UNIQUE INDEX one_primary_input
    ON analysis_input (tenant_id, owner_id, analysis_id)
    WHERE withdrawn_at IS NULL AND role = 'primary';

CREATE UNIQUE INDEX one_owner_operation
    ON correction_receipt (tenant_id, owner_id, operation_id);
~~~

These indexes describe the comparator, outside the TapDB schema. Lock
the affected file and analysis rows in a consistent order. Match the
observed revision on the withdrawal, insert a separate input row and
record the receipt. To reach the next consumer, join the first analysis
to its output through `analysis_output`, then join that output to
`analysis_input` on file and scope. Reproduce the same as-of boundary using
versioned associations. Include denied paths and each visible assertion
revision in both answers.

| Change | TapDB work | Purpose-built SQL work |
| --- | --- | --- |
| Correct one input | Owner rule, guarded replacement and native history | Guarded association update, append and transaction receipt |
| Support a second file role | Register typed semantics and owner cardinality. Update authorized readers. | Extend allowed roles and any unique predicates. Update authorized readers. |
| Add another consumer type | Register its template, allowed edges, validation and proof rule. | Reuse a common consumer key where available or introduce a relation and its joins. |
| Require faster recall | Compare frontier reads with a measured projection | Compare fixed joins with the same projection and corrected visibility |

Count changed migrations, constraints, reader and writer code, review time
and observed operating costs for both implementations. None of these
change costs has been measured. A stable, narrow schema can favor a
specialized join. [The evaluation guide](semantic-evaluation.md) separates
that comparison from the earlier identifier-only timings.
