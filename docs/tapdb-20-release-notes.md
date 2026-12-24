# TapDB 20.0.6 · Semantic lineage on PostgreSQL

**Which results need review when an input changes?** A graph can show that
two records are connected. The answer to a review question depends on what
each connection means. A material input, a shared storage location and a
document attached to a shipment have different consequences.

TapDB 20 lets the owning service publish that distinction as a versioned
rule. Callers get distinct visible results, a supporting path with revisions
for each result, and the scope of the evidence. An operator can explain an
inclusion, revisit it after a correction and see when the evidence is too
limited to draw a conclusion.

## What changed in 20.0.6?

[PR #150](https://github.com/Daylily-Informatics/daylily-tapdb/pull/150)
corrected import ordering and applied Ruff formatting. This patch requires
no schema or grant changes.

For an interrupted SQL update or first binding with an approved
[`20.0.5` successor](preserved-reservations.md), use that exact version.
The approval does not carry forward to 20.0.6.

## What changed for operators in 20.0.5?

Binding recognizes the exact SELECT-only owner policy on the retired
reference enrollment table. Forced row security and the historical rows
stay in place. No policy or grant changes are needed for this repair.

An owner may [select a successor for an interrupted first binding](preserved-reservations.md#how-can-an-owner-recover-an-interrupted-first-binding)
after the earlier stages committed. A pending SQL proposal from 20.0.4
that has never been accepted requires a new review and decision on 20.0.5.

## What changed for operators in 20.0.4?

An owner can [review successor SQL separately](preserved-reservations.md#how-can-the-owner-resume-after-a-successor-sql-plan-mismatch)
when an in-place 20.0.1 plan recovered by 20.0.2 stops before SQL execution.
The operator reuses the committed quarantine, backup and allocator results.
The installer checks the approved decision against the installed catalog
under the existing writer controls.

## What changed for operators in 20.0.3?

First adoption now preserves the proven [next reservation](preserved-reservations.md)
of a called sequence when the prior advance left it in place. Owner rename
adoption follows the recorded order of control changes, registry transition
and record transfer. Existing journals and explicit selections stay intact.

## What changed for operators in 20.0.2?

A sequence can point to an unused number already reserved by a prior handoff.
The highest identifier in a table cannot establish who owns that number.
TapDB can retain it when the original intent, committed result, journal
reservation and frozen inventory identify the same allocation.

| Starting state | Operator action |
| --- | --- |
| First adoption after a binding and issuer transition | [Use the registered primary](preserved-reservations.md#first-adoption-at-the-registered-path) with the original binding and both transition receipts. |
| First adoption after an owner rename | [Document the rename](renamed-member-adoption.md) and show that the database identity, tenant and allocator assignments survived. |
| Pending 20.0.1 backup interrupted before export by ambiguous consumption | [Review the original operation](preserved-reservations.md#recover-an-interrupted-2001-backup). Reconciliation records the decision and retains quarantine. Resume separately. |

An existing recovery authority stays in control. Missing or inconsistent
evidence stops the affected operation. Installing the package does not
adopt a member, modify a database or start a writer.

## What changed for operators in 20.0.1?

An issuer can already be running a newer registry revision than the one
recorded at its last migration. In 20.0.0 that difference stopped planning
even when the operator held both original transition receipts.

For an idle, in-place family, [select the original plan and applied result](tapdb-19-release-notes.md#recognize-a-registry-revision-already-applied-to-the-active-member)
with `applied_issuer_transition`. The installed issuer, member, runtime scope
and allocator bindings must match the evidence. Only the registry revision
may differ between the two issuer profiles.

Planning leaves the journal unchanged. A separately authorized apply records
recognition at plan acceptance. Recognition preserves history and sequence
positions and never reruns the completed issuance change. Ordinary migrations
continue to use the existing request.

## Why might a result stay in the answer after a correction?

```mermaid
flowchart LR
    S[Source] -->|contributed to| A[Portion A]
    S -->|contributed to| B[Portion B]
    A -->|input| P[Pool]
    B -->|input| P
    R[Rack] -. stored .-> B
```

Suppose the service defines origin through contribution and input edges.
Assume the caller can see all the evidence in this example.

| Recorded evidence at the time of the read | Answer to “Which sources contributed to the pool?” |
| --- | --- |
| Both portions link the source to the pool | One source, with one supporting path. Counting paths would double-count it. |
| The owner withdraws the input from portion A | The source still qualifies through portion B. The rack never qualifies. |
| The owner withdraws the last input | A fresh, complete read omits the source. The earlier assertions remain in history. |
| The caller cannot cover the requested scope | Strict mode withholds the answer. A partial result cannot establish absence. |

The service decides whether to issue a correction, repeat work or notify an
operator. A query only explains the recorded evidence.

## What can clients use?

| Question | Interface and evidence |
| --- | --- |
| Which rules does this owner support? | [Describe the registry](semantic-queries.md#expose-the-same-reads-to-http-callers) with `GET /api/semantics/v1/describe`. |
| What qualifies, and why? | [Python and HTTP reads](semantic-queries.md) use `related` for the set and `explain` for one endpoint. Inspect the rule version, witness and `meta.complete` together. |
| What if the recorded input was wrong? | [Correct an input](input-corrections.md) with authorization, revision evidence and a receipt. A new read evaluates the remaining active assertions. |
| What if evidence belongs to another service? | Local reasoning ends at a typed reference. An authorized [federated read](federated-coverage.md) reports each owner's revision and any gaps. |
| How did outside data enter the graph? | [Ingestion](ingestion.md) links source identity, typed mappings, observations and import receipts. |

Adapt the [worked example](semantic-queries.md#register-a-vocabulary-in-the-service)
with the service's own roles, visibility policy and recorded relationships.
The [PostgreSQL study](studies/semantic-postgres/README.md) compares the cost
of producing evidence with a purpose-built query.

## Who can create an object reference?

**Breaking change from 19.1.1.** The separate
`db runtime-principal object-reference-access` command and per-login
enrollment are gone. After the operator installs the new policy, a bound
tenant writer with instance `INSERT` and the active canonical reference
template for its domain and issuer can register a reference. This can
include a writer that was never enrolled. Read-only callers remain read-only.
Recording a reference gives no permission to read its target.

1. Inventory affected tenant writers and review the change with their owners
   before upgrading the database. Preserve approval and recovery records.
2. Stop on a previous explicit revocation. The migration raises an error
   naming the login. Resolve the restriction with the owner under the
   previous release before retrying. The operator retains historical approvals
   as read-only evidence.
3. Keep existing 2.0 references and their original target specifications.
   New references require template 3.0 and target EUID specification 2.0.0.
   Preserve assertion provenance up to 2,048 characters throughout the client.
4. Follow the [consumer migration guide](semantic-adaptor-migration.md)
   and the [operator procedure](operator-migrations.md). Treat writer handoff,
   database migration and service activation as separate decisions.

## Install the Python package

Use Python 3.12 or newer. Installing the package leaves existing databases
and writer assignments unchanged.

```bash
python -m pip install "daylily-tapdb==20.0.6"
```

Use the [API host](api-host.md) for a service without a GUI. The
[documentation index](README.md) covers the CLI, optional GUI and recovery.
