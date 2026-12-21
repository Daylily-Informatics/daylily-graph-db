# TapDB architecture

TapDB 20 stores what a service recorded and can explain what follows from
those facts. A stored edge might say that a library belonged to a run.
Whether the library supplied a particular result depends on the service's
versioned definition of an input. Keeping that definition in one place
lets an API client, a review screen and a background process ask the same
question.

## How does a recorded fact become an answer?

```mermaid
flowchart TD
    W[Authorized write] --> O[Typed objects and native lineage]
    W --> H[Audit history]
    C[Authorized correction] --> O
    C --> H
    O --> S[Visible assertions in one read snapshot]
    V[Owner visibility policy] --> S
    S --> Q[Evaluate a local predicate]
    R[Owner's versioned rule registry] --> Q
    Q --> A[Distinct results with a supporting path and coverage]
    A --> D[Owner reviews the evidence and decides what to do]
```

| Layer | Authority | What a caller can conclude |
| --- | --- | --- |
| Recorded facts | The writer commits typed objects and lineage with audit history. | A relationship was recorded at a particular revision. |
| Meaning | The service binds roles and predicates to exact templates and directed relationship versions. | A visible chain satisfies the named rule. A shared location can be irrelevant. |
| Coverage | The authenticated principal, tenant scope, visibility policy and traversal bounds constrain the read. | A complete answer covers the declared visible scope at this snapshot. |
| Action | The owning service authorizes corrections and decisions. | A query can support a decision. It grants no permission to perform it. |

The [semantic reader](semantic-queries.md) computes the answer on demand.
It writes no inferred edge. A [correction](input-corrections.md) can change
the next answer without rewriting the earlier observation. A typed reference
ends local reasoning. [Federation](federated-coverage.md) requires a separate
authorized request and records each responding owner's revision.

## Execution paths in TapDB 20

```mermaid
flowchart LR
  UI[Administrative console] --> API[Authenticated service API]
  SC[Service CLI] --> API
  API --> C[Explicit target and actor]
  S[Local operator CLI] --> C
  C --> R[Runtime session]
  C --> O[Operator session]
  R --> Q[Windows and audit pages]
  R --> G[Search and scoped graph]
  G --> J[Bounded lineage and JSONB predicates]
  R --> L[Semantic reads in a scoped snapshot]
  L --> P[One supporting path per result and coverage]
  R --> B[Batch creation]
  B --> T[Objects and lineage]
  T --> A[Audit revisions]
  O --> M{Typed plan}
  M -->|Compatible| E[Decision only]
  M -->|Eligible DDL| F[Writer fence and external recovery journal]
  M -->|Conversion| H[Full migration workflow]
```

[Time predicates](query-windows.md) compose with caller visibility rules.
[Batch writes](bulk-creation.md) remain inside one caller transaction.
[Timing](debug-timing.md) is scoped to an operation and stays outside the
audit journal. [Typed migrations](typed-migrations.md) separate compatibility
decisions from authorized changes.

The console presents results and supplies the revisions the operator saw.
The service owns permission, validation and transaction boundaries. The
[service CLI](service-cli.md) sends the same operations to a configured host.
Local database commands call the shared library with explicit attribution.
The [combined search contract](combined-search.md) evaluates properties at
the owner. Only a caller configured with an explicit fleet can compose
matches across service boundaries.

The current architecture centers on these principles:

- schema-stable core tables
- SQLAlchemy polymorphism for typed entities
- template packs as the source of object shape
- lineage as the authoritative relationship graph
- typed XRF objects plus lineage as the cross-service reference contract
- authenticated DAG v2 and bounded federation as the discovery contract
- explicit `uid`, `euid`, `domain_code`, `issuer_app_code`, and `tenant_id` separation
- audit, outbox, and inbox state preserved inside PostgreSQL
- CLI-driven lifecycle management

## Core Tables

| Table | Role |
| --- | --- |
| `generic_template` | Blueprint rows seeded from template packs |
| `generic_instance` | Concrete rows created from templates |
| `generic_instance_lineage` | Directed relationships between instances |
| `audit_log` | Change history and traceability |
| `outbox_event` | Delivery index for transactional outbox messages |
| `outbox_event_attempt` | Attempt history for outbox delivery |
| `inbox_message` | Durable receipt and processing state for inbound messages |

The ORM maps typed subclasses onto those tables with polymorphic identities. The type hierarchy lives in the model layer; the data stays in the core schema.

## Write path

A service imports an event, claims a natural identity and schedules a
notification. Keep the domain changes and outbox row in one transaction.
Initiate the external delivery only after that transaction commits.

```mermaid
sequenceDiagram
  autonumber
  participant A as Application
  participant T as TapDB
  participant D as PostgreSQL
  participant W as Outbox worker
  participant R as Receiver
  A->>T: Begin with actor, owner, issuer policy and tenant
  T->>D: Apply transaction-local context and check the role
  T->>D: Select live template within the allowed scope
  alt New natural identity
    T->>D: Insert typed instance and optional lineage
    D->>D: Allocate key and append attributed history
    T->>D: Enqueue the delivery
  else Identity already claimed
    D-->>T: Return the stored winner
    T-->>A: Return the claim for payload comparison
  end
  A->>D: Commit the transaction
  W->>D: Claim pending delivery and commit
  W->>R: Send using a stable deduplication key
  R-->>W: Return delivery outcome
  W->>D: Complete only the matching claim and attempt
```

If the initial write rolls back, the outbox row rolls back with it. A
receiver can accept a request before the worker records completion.
Deduplicate at the receiver and treat a stale completion as lost ownership.
For worker migration see [delivery ownership](upgrading-to-15.md#outbox-workers).

## Read path

Use [search](search-and-graph.md) to find records, [combined search](combined-search.md)
to filter reachable endpoints and [semantic queries](semantic-queries.md)
to establish why a relationship follows from a particular rule. Each method
has its own contract for filters, scope and coverage.

Search narrows candidates. Exact lookup resolves the stored identifier
under the same visibility rules. A graph page follows authoritative lineage
and projects only the public fields. Use the response's effective limits
and boundary information when interpreting missing neighbors.

```mermaid
flowchart LR
    Q[Authenticated search] --> E[Scoped exact lookup]
    E --> P[Bounded adjacency page]
    P --> L[Visible local records]
    P --> X[Typed external reference]
    X -->|Opaque identifier| S[Leaf]
    X -->|Owner and declared version| F[Caller-owned federation]
    F -->|Explicit service and credentials| R[Remote exact lookup]
    P -->|Truncation or invalid record| B[Visible boundary]
```

A TapDB-owned graph read uses one read-only snapshot. A caller supplying a
transaction owns its isolation. The [DAG contract](dag_spec.md) describes
invalid records and partial results. A copied identifier cannot create an edge.

### Exact reads and transaction ownership

| API | Transaction and result |
| --- | --- |
| `resolve_object(session, selector)` | Uses the caller's session and returns the attached ORM object and record type. Normal autoflush applies. |
| `get_object(session, selector)` | Projects a plain payload in that same transaction, including the caller's own visible changes. |
| `connection.read_object(selector)` | Opens a fresh runtime transaction for each call and returns a plain payload. Pending changes in another session remain invisible. |

A typed selector targets one table. An untyped EUID lookup searches all
three governed record types and rejects ambiguous matches. TapDB reuses
parameterized ORM statements. Each lookup binds its own values and checks
the stored EUID declaration after resolving a unique match.

Independent reads can run in the caller or in a child process. Each process
owns its engine and its share of the pool. A child receives the selector,
attribution and optional transaction settings. Sessions, ORM objects and
transaction snapshots stay in their owning process. Every read installs its
own tenant and audit context. Keep related reads in one caller session when
they must share a snapshot.

The [runtime settings](runtime-and-cli.md#runtime-read-settings) separate
application concurrency from PostgreSQL's parallel query workers. Count the
caller in the process allocation, and budget separately for each service
replica and any web or admin pools.

## Identity Layers

TAPDB uses several identity layers that should not be conflated:

- `uid`: internal BIGINT database identity
- `euid`: external Meridian EUID
- `domain_code`: database domain used for row visibility
- `issuer_app_code`: repository owner token used for row visibility
- `tenant_id`: application tenancy scope

The repository code, schema, and CLI all follow that separation. Natural
identity claims explicitly select `IdentityScope.GLOBAL` or
`IdentityScope.TENANT`; tenant claims include the tenant in their uniqueness
boundary. Existing global identities are not rewritten when tenant support is
introduced.

## Scope and issuance

A runtime transaction sets the database role and request context together.
The tenant allowlist belongs to the transaction. Template resolution also
depends on the database, owner and authorized scope. Keep a connection pool
within one configuration and credential policy.

Allocation uses a separate issuance profile. Read a stored key with its
declared version. A registry update cannot change a tenant, grant a writer
access or change an old key. See the [reader and writer transition](upgrading-to-15.md).

## External References and Federation

Cross-service relationships use one canonical shape: a local source has a
persisted lineage edge to an XRF created through `ExternalReferenceService`.
`TapDBObjectTarget` identifies an exact graph-expandable TapDB object;
`ExternalIdentifierTarget` represents an explicitly scoped, non-expandable
identifier. Copied EUID fields, URLs, and graph-shaped metadata are not edges.

`tapdb.dag_v2` projects these references for authenticated exact lookup,
bounded search, and graph traversal. `DagV2FederationClient` composes a caller's
explicit fleet through an application-supplied authenticated transport. TapDB
validates manifests, bounds work, namespaces global node IDs, and preserves
partial-failure receipts; applications still own credentials, service
admission, remote validation, and visualization.

## Runtime Surfaces

The codebase exposes four main surfaces:

- the `tapdb` CLI for config, bootstrap, schema, runtime, UI, and auth lifecycle
- the Python library for application code that needs to resolve templates or create instances
- the single `daylily_tapdb.gui` web stack, used both standalone and embedded
- PostgreSQL for authoritative storage, triggers, and row-level scoping

The CLI is the operational boundary. Runtime commands always use an explicit
`--config <path>`. That config resolves one target: client namespace, logical
database namespace, PostgreSQL schema, and physical database connection.

The canonical GUI retains all legitimate functionality formerly implemented by
`admin.main`, including account flows, overview, object/template/lineage and
repair operations, audit, inventory, readiness, Meridian checks, metrics,
runtime status, backup/recovery, bounded search, and the rich graph explorer.
The removed DAG-v1 proxy and duplicate external-link writer are not supported
capabilities and have no compatibility route.

## Operator boundary

Use a separate operator connection for schema changes and reviewed access
grants. The runtime cannot perform schema maintenance. An upgrade preserves
existing keys and their declarations. Changing future issuance is a separate
operator decision.

For a planned change, retain the source evidence and recovery family. For an
interrupted command, reconcile the original attempt before resuming. See
[operator migrations](operator-migrations.md) and [staged recovery](backup-and-recovery.md).

## Capacity and limits

A small graph response and a small database workload are different things.
Inspect results for truncation, account for shared-target lock waits and size
the complete recovery evidence, including history. The default full inventory
limits are 250,000 rows and 128 MiB. An object count alone cannot predict
restore capacity. Use [the opt-in kit](../tools/db_loadtest/README.md) on a
dedicated target to compare workloads. Keep client revisions, pool settings,
dataset shape and server version with the results.
