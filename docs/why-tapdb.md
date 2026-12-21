# Why use TapDB on PostgreSQL?

*Engineering design review / Object identity, semantic lineage and distributed ownership*

**TapDB 20 lets a service explain why a record belongs in an answer.**
One service might need every participant in a run. Another investigation
needs only the inputs that contributed to a result. Reusing a membership
query for both can put unrelated records under review. The service can
[define both questions](semantic-queries.md), version their meaning and
show the evidence behind each result.

TapDB stores typed objects and relationships in PostgreSQL. Independent
services can connect their records through typed references while keeping
their own databases, access policies and decision rules.

> **TapDB is a PostgreSQL-backed, template-driven, polymorphic object graph framework that enables independently owned systems to participate in a governed, distributed graph without requiring a shared physical database or a continually expanding relational schema.**

Two scans belong to the same tube. Both files are correct. A reviewer selected the wrong one as primary. **What should change?** Only the selection. An investigator still needs both attachments, the earlier choice, who withdrew it and why. Tomorrow the same dispute might concern an input to an analysis. How much of the first repair can the second service reuse?

**FIG-1 / Which fact changes when the reviewer withdraws a selection?**

```mermaid
flowchart LR
  T[Tube] --> A[Attachment A] --> X[Scan 1]
  T --> B[Attachment B] --> Y[Scan 2]
  T --> C[Primary selection C] -.-> Y
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class C focus
```

B and C connect the same objects. Retiring C leaves B intact. The middle boxes denote distinct assertions, each with its own identity and revision.

**Use TapDB when several kinds of records need the same identity, history, correction and reference rules.** For a stable service with a handful of well-defined joins, relational tables and explicit constraints are often simpler. Both designs keep PostgreSQL.

| What the extension demonstrated | What specialized SQL did better |
| --- | --- |
| One review template connected nine existing kinds through 12 links. No new table, column, mapped class or migration was needed. | Purpose-built SQL had the lowest median on all 27 read questions. Finding a result’s specimen took `0.91 ms` against `7.67 ms` for the TapDB prototype. |
| The service reused an existing correction mechanism. It still supplied the rule for withdrawing a selection. | A narrow transaction also preserved the files, recorded the change, replayed a receipt and rejected a stale edit. |

The [comparative study](studies/object-graph/README.md) reports all 10,800 timed reads, the two untimed exercises and the limits of the comparison. The cost of adapting a second service remains unmeasured.

## Where does the schema live?

TapDB stands for **Templated Abstract Polymorphic Database**. PostgreSQL defines the durable record shapes. Versioned templates describe domain kinds. SQLAlchemy chooses a Python class for each row. A typed lineage record expresses what one instance asserts about another.

**FIG-2 / How can different domain kinds share a Python class?**

```mermaid
flowchart LR
  S[Specimen template] --> I[Specimen]
  E[Extract template] --> J[Extract]
  I --> C[content_instance]
  J --> C
  A[Analysis template] --> K[Analysis] --> W[workflow_instance]
  R[Result template] --> F[Result] --> D[file_instance]
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class C focus
```

Read left to right as template, example instance and mapped class. The downstream fixture used eight template kinds and three concrete instance classes. Five material kinds shared one class.

The [abstract base](https://github.com/Daylily-Informatics/daylily-tapdb/blob/f8662b954b11b0bbe0d5f238eed01cb7e193223a/daylily_tapdb/models/base.py#L17-L50) supplies common fields without a table of its own. Each of the three mapped roots uses [single-table inheritance](https://docs.sqlalchemy.org/en/20/orm/inheritance.html). A discriminator selects a registered subclass. The [instance factory](https://github.com/Daylily-Informatics/daylily-tapdb/blob/f8662b954b11b0bbe0d5f238eed01cb7e193223a/daylily_tapdb/factory/instance.py) resolves the mapping from the template. Registering a new template can reuse an existing class. New Python behavior still requires code.

| Mapped root | Question it answers |
| --- | --- |
| [generic_template](https://github.com/Daylily-Informatics/daylily-tapdb/blob/f8662b954b11b0bbe0d5f238eed01cb7e193223a/daylily_tapdb/models/template.py) | Which versioned definition and property rules apply to this kind of record? |
| [generic_instance](https://github.com/Daylily-Informatics/daylily-tapdb/blob/f8662b954b11b0bbe0d5f238eed01cb7e193223a/daylily_tapdb/models/instance.py) | Which particular object was recorded, under what scope and at which revision? |
| [generic_instance_lineage](https://github.com/Daylily-Informatics/daylily-tapdb/blob/f8662b954b11b0bbe0d5f238eed01cb7e193223a/daylily_tapdb/models/lineage.py#L26-L45) | Which directed claim connects these two instances? Local foreign keys identify the endpoints. A separate type identifies the relationship. |

A local `uid` is a row key. A Meridian `euid` identifies a persisted record. A `record_revision` selects a state of that record. The database domain, owner token and tenant govern different parts of [identity and scope](https://github.com/Daylily-Informatics/daylily-tapdb/blob/f8662b954b11b0bbe0d5f238eed01cb7e193223a/docs/identity-and-scoping.md). Treat the external identifier as opaque. Knowing one confers no permission to read, link or alter its target.

Keep durable links in lineage. Searchable JSONB can describe a file or hold an integration payload. A copied identifier cannot take the place of a relationship. The service owns endpoint types, cardinality, allowed transitions and authorization. PostgreSQL enforces the constraints the design actually declares.

## What changes when two teams need a review?

Receiving wants to investigate two misplaced tubes. An analysis team wants to challenge the inputs to a result. Both need to distinguish **what the review concerns** from **what the reviewer cites**. One review template instantiated both records as `workflow_instance`.

**FIG-3 / How did one template cover two investigations?**

```mermaid
flowchart LR
  T[Review template] --> A[Receiving review]
  T --> B[Analysis review]
  A -->|concerns| C["Package, 2 kits, 2 tubes"]
  A -.->|cites| D["Image, 2 scans"]
  B -->|concerns| E["Analysis, 2 libraries"]
  B -.->|cites| F[Result file]
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class T focus
```

Receiving used five subject links and three citations. Analysis used three subject links and one citation. The two libraries had different kinds. All 12 links stayed within one owner.

The 232 prior links kept their revisions. Four forward and 12 inverse lookups returned the expected identifiers. The receiving query still found six physical tubes. A service rule rejected a tube offered as file evidence. That rejection shows exactly where the domain constraint lived.

### Could ordinary PostgreSQL do the same thing?

Yes. A relational team could give every object a shared key and store typed links in one association table. It could use constrained subtype tables, a registry of legal endpoint pairs and versioned history. A new pairing might then require only inserts. The choice is whether to maintain that machinery across services or adopt the framework’s conventions.

| Change | What can stay stable | What the owner still designs |
| --- | --- | --- |
| Another kind mapped to an existing class | Object tables and mapper hierarchy | Template, validation, API and presentation |
| A new use for a link | Stored endpoints and link table | Meaning, direction, eligibility, cardinality and access |
| A busy query or stricter invariant | The recorded domain facts | Query plan, index, transaction or constraint. These may require a schema migration. |

A vocabulary with hundreds of undocumented predicates is a schema that is hard to inspect. Publish a definition, owner, version, legal endpoints and examples for each predicate. A new relationship is cheap to store only when its meaning and invariants are clear.

## Can a service repair one claim and keep the evidence?

In the scan example, the owner allowed withdrawal only while both attachments remained valid. The [correction plan](https://github.com/Daylily-Informatics/daylily-tapdb/blob/f8662b954b11b0bbe0d5f238eed01cb7e193223a/daylily_tapdb/history.py#L422-L493) included the prior selection revision and revisions of the tube and selected file. The service supplied the actor and reason. The transaction retired the selection at revision 2. The attachments, the tube and both files stayed at revision 1.

**FIG-4 / What happens after the first correction commits?**

```mermaid
flowchart TD
  P[Two plans expect revision 1] --> A[Apply the first plan]
  A --> R[Selection retired at revision 2]
  R -->|Same operation and plan| B[Replay original receipt]
  R -->|Different stale plan| C[Revision conflict]
  R -->|Earlier snapshot| D[Active at revision 1]
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class R focus
```

Both implementations handled a retry and a competing stale edit. The competing operations ran in sequence. Concurrent writers and cross-tenant access were outside the exercise.

| Purpose-built PostgreSQL | TapDB on PostgreSQL |
| --- | --- |
| A scan row holds a primary flag and role revision. A partial unique index limits selection to one per owner. A transaction locks the row and records an attributed change. | The selection has its own identity. The plan names the exact claim and endpoint revisions. A service validator decides whether the change is legal. |
| A unique operation key retrieves the prior receipt. A history table returns the two states of this role. The transaction lacks independent endpoint revision preconditions. | The framework checks the plan and replays a matching receipt. A [historical read](https://github.com/Daylily-Informatics/daylily-tapdb/blob/f8662b954b11b0bbe0d5f238eed01cb7e193223a/daylily_tapdb/history.py#L298-L420) reconstructs earlier local state within retained evidence and access scope. |

A local snapshot cannot recover an unrecorded fact or establish the simultaneous state of another database. A scan-specific history table cannot by itself reconstruct a whole session. Comparing those guarantees matters more than counting tables in isolation.

## How does the graph cross a database boundary?

An analysis service needs to name the library that supplied a result. A material service owns the library. Copying the library into the analysis database would leave two records to reconcile. Instead the analysis service stores a typed external reference, called an **XRF**, and a local lineage assertion linking the analysis to that reference.

**FIG-5 / Who owns the link and who owns the library?**

```mermaid
flowchart TD
  subgraph A["Analysis service / local transaction"]
    N[Analysis] -->|Local lineage| X[Typed reference]
  end
  X -.->|Service ID and EUID| O[Authorized graph client]
  subgraph B["Material service / separate transaction"]
    S[Extract] -->|Local lineage| L[Library]
  end
  O -.->|Exact lookup| L
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class X focus
```

Solid links are local assertions. The dashed route is a client operation. A reference may be shared by several local sources, each with a separately attributable link.

The [external reference contract](https://github.com/Daylily-Informatics/daylily-tapdb/blob/f8662b954b11b0bbe0d5f238eed01cb7e193223a/docs/external-references-and-federation.md) keys a TapDB target by the exact service ID and the target’s persisted EUID. The owner also declares the identifier specification. The local service uses `ExternalReferenceService` to attach, replay, detach or reconcile links. Detaching one assertion preserves the shared reference and every other owner’s claim.

An opaque identifier, such as a DOI, has a namespace, kind, exact value and scope. It ends the walk. TapDB does not fetch a URL to turn it into an object. For new object references the [19.1.0 contract](https://github.com/Daylily-Informatics/daylily-tapdb/blob/d75ab1b39d40dd10d8dfa73c8372ca6597bd74ce/docs/external-references-and-federation.md#public-lifecycle-api) uses template `3.0` and specification `2.0.0`. An existing historical reference can be reused. This version detail is separate from the 19.0.3 timing study.

| Local foreign key | Typed external reference |
| --- | --- |
| The database can enforce the existence of a referenced local row inside the transaction. | The local key protects the reference row. The other service decides whether its target exists, is current and is visible. |
| A join can read related rows under the same transaction snapshot. | The client combines authorized responses from different snapshots. An ownership change or service rename requires an explicit identity transition. |
| The database can reject an invalid local link immediately. | The source can record what it asserted even when the destination cannot be reached. Resolution and freshness remain separate facts. |

### What is implemented today?

The [DAG v2 client](https://github.com/Daylily-Informatics/daylily-tapdb/blob/f8662b954b11b0bbe0d5f238eed01cb7e193223a/daylily_tapdb/federation.py#L270-L352) accepts an explicit set of service origins and an authenticated transport. It checks service identities, looks up exact owners, composes bounded graphs and retains individual assertion evidence. The [combined search contract](https://github.com/Daylily-Informatics/daylily-tapdb/blob/f8662b954b11b0bbe0d5f238eed01cb7e193223a/docs/combined-search.md#explicit-federation) additionally requires an advertised capability from each owner. Each local service evaluates the caller’s access independently. A local search never contacts a peer on its own.

A client can start with the authenticated [DAG manifest and object lookup](https://github.com/Daylily-Informatics/daylily-tapdb/blob/f8662b954b11b0bbe0d5f238eed01cb7e193223a/docs/external-references-and-federation.md#dag-v2-producer-contract). Graph search discovers candidates. Exact object lookup establishes the owner. The composed graph can show a bridge between services without creating a new assertion in either database.

In combined search, an outward typed assertion consumes a hop. The client deduplicates matching targets by service and EUID. Strict mode fails when a required owner is unavailable. Explicit partial mode can retain results with warnings and receipts. Root failure, contradictory evidence or an overall deadline still fail the operation. A traversal limit can truncate an otherwise successful query.

**An empty, incomplete answer cannot establish absence.** A reader needs to know which owners responded, what each could expose, the snapshot boundaries and what stopped traversal. The framework supplies composition mechanisms. The local study measured neither the speed nor the completeness of a live federation.

### What would an impact investigation ask?

**FIG-6 / Which released results could depend on a recalled lot?**

```mermaid
flowchart TD
  L[Lot] --> B[Batch] --> M[Material]
  M --> X[First analysis] --> R[Result] --> D[Delivery]
  M --> Y[Reanalysis] --> V[Revised result] --> E[Later delivery]
  D -.-> Q[Review by release authority]
  E -.-> Q
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class Q focus
```

Illustrative impact path. Each arrow summarizes recorded evidence that an authorized caller would have to resolve. The two deliveries remain distinct. A candidate for review carries no disposition.

A service can add its evidence without adopting the other services’ table layouts. That is the strongest reason to consider this design. It still requires a stable identity contract, compatible relationship meanings, recorded input links and a policy for unresolved owners. A missing dependency will remain missing however expressive the graph query is.

## Which conclusions follow from a path?

Consider a result built from two libraries from the same specimen. Other libraries share the run. Following every link would attribute the result to the wrong specimens. The **type and direction of each step** determine the answer.

**FIG-7 / Why does the result have one source while the run has many participants?**

```mermaid
flowchart TD
  A[Specimen A] --> P[Portion] --> E[Extract]
  E --> S[Short library A]
  E --> L[Long library A]
  S --> X[Analysis A]
  L --> X
  X --> F[Result A]
  S -.-> U[Short run]
  B[Short library B] -.-> U
  L -.-> V[Long run]
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class X,U focus
```

Follow solid arrows backward from the result through actual inputs. The two paths converge on specimen A. Dashed arrows record participation. They admit B to a run inquiry only.

In [TapDB 20](tapdb-20-release-notes.md), an owner can give a question
a name, bind it to the exact relationships that support it and publish a
version. A rule can traverse a link in reverse, combine named steps or
repeat an allowed relationship. Every step must be visible to the caller.
A local explanation ends at a typed reference to another owner.

| Question | Permitted reasoning in the example |
| --- | --- |
| What directly supplied this library? | `prepared_short` is a kind of `prepared_library`, itself a direct source relationship. The inverse points to the extract. A general source claim cannot imply a particular method. |
| What material came before it? | Compose one or more material ancestry steps to reach the extract, portion and specimen. Direct source remains one hop. |
| Which specimen supplied a result? | Walk from the result to its analysis, back through actual inputs and then through material ancestry. Restrict the final kind to specimen. |
| Who was on the run? | Follow inverse membership first, then material ancestry. A run with 384 represented specimens still has zero material ancestors in this vocabulary. |

**What the caller can defend.** The [read contract](semantic-queries.md#interpret-evidence-after-a-correction)
reports the owner, snapshot, rule version and coverage. Each distinct
answer includes one ordered path of assertion identities, directions and
revisions. A result can survive withdrawal of one input if a second path
still supports it. Counting paths would double-count the specimen.
Counting every run participant would include unrelated material.

**What still requires judgment.** The owner decides which relationships
count and whether a corrected input warrants a rerun. A current explanation
cannot reproduce an earlier review on its own. Retain the original rule
and evidence when the decision must be reproducible.

The [original prototype](studies/object-graph/README.md) measured identifier
sets. The [later PostgreSQL study](studies/semantic-postgres/README.md)
also measured explanations and withdrawals. Fixed SQL was faster on those
local workloads. The reason to adopt a shared reader is to keep meanings,
visibility and evidence consistent as questions change. For a stable query
with a tight latency budget, compare the two using equivalent answers.

## Which parts should run on the read path?

Start with one authorized service operation for each write. Persist the record, its supporting assertions and any outbox event in the same local transaction. Serve routine reads through a documented API using scoped SQL. A graph traversal is useful for open-ended investigation. A known, frequent query can use a specialized join.

**FIG-8 / How can a fast read preserve the authoritative write path?**

```mermaid
flowchart TD
  W[Service command] --> A[Owner checks and transaction]
  A --> R[TapDB records in PostgreSQL]
  R --> H[Revisions and receipts]
  R --> S[Scoped SQL]
  R -.-> P[Optional indexed projection]
  S --> Q[Authorized read API]
  P -.-> Q
  Q --> C[User interface or automation]
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class R focus
```

Proposed read design. A projection can serve the same API if it preserves scope, source revisions and freshness. Only the issuing service changes the source records.

For the 384-member example, walking the whole graph can touch **1 + 384 × 4 = 1,537 nodes**. The root is a run. Each branch adds a library, extract, portion and specimen. The [local combined search ceiling](https://github.com/Daylily-Informatics/daylily-tapdb/blob/f8662b954b11b0bbe0d5f238eed01cb7e193223a/docs/combined-search.md#request-rules) is 1,000 nodes, even if only 384 identifiers match. More pages cannot recover a truncated walk. The benchmark used a scoped query over the mapped tables, outside that endpoint.

For this workload, compare a complete set query with a rebuildable PostgreSQL projection. Carry source revisions, authorized visibility and a freshness boundary. Require the authoritative read path for read-after-write decisions. Adding another database brings synchronization, retraction, backup and access-control work. A recurring need for RDF interchange or inference may justify that cost.

## When would another model fit better?

| Approach | A good reason to use it | Cost to budget for |
| --- | --- | --- |
| Purpose-built PostgreSQL | A stable core with strong [foreign keys and checks](https://www.postgresql.org/docs/18/ddl-constraints.html), predictable joins or [recursive queries](https://www.postgresql.org/docs/18/queries-with.html). | Teams design the shared identity, history, evidence and correction model they need. |
| TapDB on PostgreSQL | Frequent new kinds and associations across systems that must cite and correct individual claims. | Indirection, scope checks, rule governance and specialized work on high-volume reads. |
| MongoDB | A document is usually read as a unit. Selective embedding keeps the common case local. [Graph lookup](https://www.mongodb.com/docs/manual/reference/operator/aggregation/graphLookup/) can traverse references. | Shared records complicate embedding. Cross-document validation, change history and proof need explicit designs. |
| Ontotext GraphDB | An RDF vocabulary, [SPARQL paths](https://www.w3.org/TR/sparql11-query/#propertypaths) or reusable [inference](https://graphdb.ontotext.com/documentation/10.8/inference.html) is itself a product requirement. | Map assertion provenance, identity and visibility. Account for inference build, invalidation and refresh. |

RDF already has globally identified resources, formal vocabularies and [federated queries](https://www.w3.org/TR/sparql11-federated-query/). [SHACL](https://graphdb.ontotext.com/documentation/10.8/shacl-validation.html) checks graph shapes. Inferring that an endpoint has a type is a different operation from rejecting an invalid write. TapDB’s contribution is the combination of reusable transactional objects, governed identity and addressable claims. Establishing research novelty would require a separate review.

### What do other laboratory systems illustrate?

The systems below illustrate architecture choices. None was a participant in the measured comparison. Workflow engines, evidence stores and release policy can have different owners even when they share database technology.

| Example and evidence | Design lesson |
| --- | --- |
| [Labbit architecture](https://www.ontotext.com/blog/advancing-clinical-diagnostics-with-knowledge-graphs/) and customer accounts for [Veracyte](https://www.labbit.com/customers/veracyte) and [Helix](https://www.labbit.com/customers/how-helix-replaced-a-legacy-lims-with-labbit-to-enable-scalable-high-performance-laboratory-operations) | Labbit describes Camunda BPMN, RDF in GraphDB, provenance and versioned changes. The vendor accounts describe deployment and parallel work. They do not establish identical customer configurations. |
| [Roche research automation](https://camunda.com/blog/2019/09/pharma-research-automation-camundacon-2019/) and [AutoLab](https://pmc.ncbi.nlm.nih.gov/articles/PMC11916402/) | A standalone workflow engine can coordinate instruments and applications while existing laboratory systems retain their records. |
| [iPSpine case study](https://link.springer.com/article/10.1007/s10270-022-01070-5) | A Flowable research implementation uses case management for work that changes with the evidence. It gives a design precedent, with no production genomics claim. |
| [Clarity LIMS](https://help.claritylims.illumina.com/clarity-lims-v6.2-and-lablink-v2.4/technical-overview) and [Sequencescape](https://github.com/sanger/sequencescape) | Clarity documents PostgreSQL and file references. Sequencescape uses MySQL and asynchronous warehouse integration. Neither example requires a graph database. |
| [LabDB](https://pmc.ncbi.nlm.nih.gov/articles/PMC8019398/) | The authors describe a relational system and propose a PostgreSQL design with generic records, flexible data and recursive links. This is a close precedent for separating physical and domain schema. |

**FIG-9 / Why separate a case, a shared process and a release decision?**

```mermaid
flowchart TD
  A[Order A] --> R[Shared run]
  B[Order B] --> R
  C[Order C] --> R
  R --> E[Run evidence]
  E --> Q[Per-order policy]
  B -.->|Exception| Q
  Q --> D[Release A and C]
  Q --> H[Hold B for review]
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class H focus
```

Illustrative policy outcome. A case can remain open after the run succeeds. A run-wide fault would instead identify all members for review.

Business Process Model and Notation (BPMN) can express repeatable work. Case Management Model and Notation (CMMN) can represent an order with exceptions, replacements and discretionary tasks. A workflow engine owns attempts and retries. A record service owns the observations. A designated decision maker applies policy to the evidence. TapDB supplies persistence to applications in any of these roles.

## What evidence would change the recommendation?

**Repeat the correction on an analysis input.** Preserve both files, withdraw one disputed link, reproduce the earlier answer and handle retries, stale plans, simultaneous writers and a hidden intermediate. Compare changes to service code, constraints, migrations and engineering hours. If an existing SQL library already supplies the same guarantees at lower cost, keep it.

**Then add an independent owner.** Compare conventional PostgreSQL services, TapDB services and an RDF read model under the same authorization and correction cases. Measure the work to introduce and replace a service, the time until a correction becomes visible, complete-query p95 and how often a partial response is misread as complete. None of those outcomes can be inferred from local read latency.

The historical comparison covers the [reviewed TapDB source](https://github.com/Daylily-Informatics/daylily-tapdb/tree/f8662b954b11b0bbe0d5f238eed01cb7e193223a), the 19.0.3 pilot and the [study’s full methods and results](studies/object-graph/README.md). For current behavior see the [20.0.0 query contract](semantic-queries.md), the [paired local study](studies/semantic-postgres/README.md) and the [implementation guide](architecture.md).
