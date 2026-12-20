# What does a reusable object graph cost to read?

*Comparative study / 19 December 2026 / Two workloads, four models, five strategies*

**Purpose-built PostgreSQL had the lowest median on all 27 questions.** All five strategies returned the expected identifier sets across 10,800 timed reads. The clearest case for TapDB came from changing the model. A review linked nine existing kinds without a physical schema change. The timing comparison measures the price of particular read paths. It cannot say whether a team will save engineering time.

This study accompanies [Why use TapDB on PostgreSQL?](../../why-tapdb.md). The [aggregate dataset](latency.csv) reports each setup and the pooled result for every question and strategy. It contains no object identifiers. The reported times cover one local client on generated data.

**FIG-10 / How long did it take to find all 384 specimens on one run?**

![How long did it take to find all 384 specimens on one run?](run-latency.svg)

Warm local client latency in milliseconds. Each strategy has 80 timed reads. The two marks show percentiles of observed latency, with no estimate of uncertainty. Inference build time was outside the measurement.

On this wide read, explicit GraphDB paths took `15.57 ms` at the median and precomputed inference took `7.29 ms`. TapDB took `10.03 ms`. Tailored SQL took `1.69 ms`. The inference result is a reason to measure refresh and retraction costs before choosing a read model.

The two setup medians for the TapDB read were `9.84 ms` and `10.10 ms`. Their p95s were `10.84 ms` and `13.04 ms`. The pooled p95 is `11.10 ms`. Pooling combines observations before taking a percentile, so it need not give the average of the setup percentiles.

## What did the study compare?

The study used three database engines. Two designs shared PostgreSQL. GraphDB ran the same facts in two repositories with different reasoning strategies. A versioned relationship registry compiled the TapDB queries to SQL. This was a research module operating on mapped tables in a scoped session, outside the public graph endpoint.

| Strategy and versions | Representation and query path |
| --- | --- |
| PostgreSQL `18.6` | Four receiving tables and nine downstream tables. Indexed foreign keys, recursive containment and direct joins over a fixed chain. No precomputed closure. |
| TapDB `19.0.3` on PostgreSQL `18.6` | SQLAlchemy `2.0.59`, row-level scope and repeatable-read session. The prototype expanded permitted predicates and used recursive SQL for transitive relationships. |
| MongoDB Community `7.0.50` | PyMongo `4.20.3`. One document per object, indexed references and short arrays. Server-side lookups and `$graphLookup` followed the selected relationships. |
| GraphDB Free `10.8.13` with paths | Explicit RDF statements and SPARQL paths. The empty ruleset left path expansion to query time. |
| GraphDB Free `10.8.13` with inference | A second repository in the same JVM used `rdfsplus-optimized` with subproperties, inverse properties and transitivity. |

The harness loaded TapDB through its factory and used the resulting objects and assertions to build the other representations. The comparison matched domain kinds, object identifiers and directed facts. The alternatives carried less ownership and revision evidence. The PostgreSQL arms shared a server and client session. A timing difference includes query shape, policy, driver and transport effects. It cannot isolate object mapping overhead or rank equivalent end-to-end products.

### How were the observations collected?

Each workload had two independent database setups. Each question and strategy ran eight warm-ups and 40 timed reads per setup on Linux x86-64 with Python `3.12.16` and persistent connections. The harness shuffled questions and strategies with seed `298307`, pairing each strategy with the same root and expected set. It rotated receiving cases and sampled downstream roots.

Client wall time included parameter binding, local transport, decoding and conversion to a set of IDs. The harness compared sets after stopping the clock. The 18 receiving questions produced `7,200` measured reads and the nine provenance questions produced `3,600`. Each question has `5 × 2 × 40 = 400` timed reads across strategies.

The median pools 80 observations per cell. The nearest-rank p95 is the 76th sorted observation. Repeated requests on two setups share state. They are not 80 independent deployments. The study excluded cold start, ingest, inference build, storage, writes, concurrent clients, proof construction and federation. Results apply to the versions and workload shown.

## How can a receiving query get the count right and the tubes wrong?

An accession session groups the work. Top-level packages, kits and loose tubes may arrive together. A package may contain another package, a kit or a tube. A kit may contain another kit or a tube. Each item has exactly one current assignment, either at the session root or under a physical parent. Placement must be acyclic.

**FIG-11 / What can a session receive directly?**

```mermaid
flowchart TD
  S[Session] --> P[Package]
  S --> K[Loose kit]
  S --> T[Loose tube]
  P --> I[Inner package] --> J[Kit]
  P --> U[Tube in package]
  K --> L[Inner kit] --> V[Tube in kit]
  T --> M[Material]
  T -.-> D[Scan]
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class S focus
```

The top row of relationships identifies context. Below those roots, containers supply physical parents. The scan is attached evidence. The tube may be empty or have one current fill.

Each package or kit may have images. A tube may have several scans and at most one selected primary scan, which must already be attached to it. A separate intended kit can disagree with actual placement. One original receipt per item is assumed here. Multiple receipts would require explicit events.

**FIG-12 / Which two tubes were swapped even though both counts match?**

```mermaid
flowchart TD
  P[Package] --> K1[Kit 1]
  P --> K2[Kit 2]
  K1 --> A[T1 and T2]
  K1 --> T6[T6]
  K2 --> T3[T3]
  K2 --> B[T4 and T5]
  K1 -.->|Expected| T3
  K2 -.->|Expected| T6
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class T3,T6 focus
```

P06 has three tubes in each kit. Solid arrows show observed placement. Dashed arrows show the two disagreements. T3 belongs in kit 1 and T6 in kit 2.

The relational design expresses the mismatch directly. Its recursive query finds tubes through any number of container levels and compares the observed parent with the intended kit. The fixture excluded cycles before load. This excerpt illustrates the read logic.

```sql
WITH RECURSIVE tree AS (
  SELECT id, kind, parent, intended
  FROM receiving.item
  WHERE root = $1 OR parent = $1
  UNION ALL
  SELECT c.id, c.kind, c.parent, c.intended
  FROM receiving.item AS c
  JOIN tree AS p ON c.parent = p.id
)
SELECT id FROM tree
WHERE kind = 'tube' AND intended IS NOT NULL
  AND parent IS DISTINCT FROM intended
```

**FIG-13 / Which four tables encode receiving in PostgreSQL?**

```mermaid
flowchart LR
  S[Session] -->|Original receipt| I[Item]
  S -->|Top level| I
  I -->|Parent or intended kit| I
  I -->|At most one fill| M[Material]
  I -->|Owner| F[Evidence]
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class I focus
```

Item stores kind, root, parent, original session and intended kit. Evidence stores owner, kind and primary flag. A partial unique index prevents a second primary for the same owner.

Local keys enforce existence, a root-or-parent choice, no direct self-parent and at most one fill per tube key. An item key alone cannot ensure the target is a tube. Longer cycles and atomic moves need additional enforcement. The shared fixture validator rejected ten invalid shapes before load, including a cycle, double fill and selection of another tube’s scan. That does not prove every backend rejects invalid direct writes.

### Which shortcuts lose a valid record?

**FIG-14 / Why would requiring a kit lose one of eight tubes?**

```mermaid
flowchart TD
  S[Session] --> P1[P1]
  P1 --> K1[K1] --> T2[T2]
  P1 --> P2[P2]
  P1 --> P3[P3]
  P2 --> K2[K2]
  P2 --> K3[K3]
  P2 --> K4[K4] --> T3[T3]
  P2 --> T1[T1]
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class T1 focus
```

In P07, P2 has four direct children. K2 and K3 are empty. T1 is directly under P2, so a mandatory kit join misses it. The next figure expands P3.

**FIG-15 / Where do the other five tubes enter the same session?**

```mermaid
flowchart TD
  P3[P3] --> K5[K5]
  P3 --> K6[K6]
  P3 --> K7[K7]
  K5 --> A[T4 and T5]
  K6 --> B[T6]
  K7 --> C[T7 and T8]
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class P3 focus
```

P3 accounts for five tubes, P2 for two and K1 for one. Variable depth posed little difficulty for recursive SQL. Its median for all eight was `0.97 ms`, compared with `2.64 ms` for the TapDB prototype.

**FIG-16 / Which records count as physical ancestors?**

```mermaid
flowchart TD
  S[Session] --> P[Package] --> K[Outer kit]
  K --> J[Inner kit] --> T[Tube]
  P -.-> I[Package image]
  J -.-> H[Kit image]
  T --> M[Material]
  T -.-> A[Scan 1]
  T -.-> B[Scan 2]
  T -->|Primary| B
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class T focus
```

NEST has three physical ancestors and four context ancestors including the session. Following an image or scan as physical contents would change the question.

**FIG-17 / Which session should show a transferred tube?**

```mermaid
flowchart TD
  A[Session A] --> P[Package] --> T2[T2]
  B[Session B] --> K[Kit] --> T1[T1]
  A -.->|Originally received| T1
  A -.->|Originally received| T2
  T1 --> M[Material]
  T1 -.-> D[Scan]
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class T1 focus
```

MOVE is an after-move snapshot. A received both tubes, now holds T2 and still has its original receipt for T1. B now holds T1. The move transaction itself was outside the timing study.

The receiving workload contained 24 copies of ten cases. Each set included one two-session move. The `3,336` nodes comprised 264 sessions, 192 packages, 408 kits, 696 tubes, 624 materials, 648 scans and 504 images, with `5,496` asserted links. The files were represented by records only. P01 through P07, B01, NEST and MOVE are the fixture’s case labels. Short tube and kit labels are local to each case.

## Which path connects a result to a specimen?

The second workload had 1,152 cases in four groups of 96 and two groups of 384. Each group shared a short-read run and a long-read run. Each case had one specimen, portion and extract, two libraries, one analysis and one result. The fixture contained `8,076` nodes and `10,368` asserted links.

**FIG-18 / Where do normalized tables separate membership from contribution?**

```mermaid
flowchart TD
  S[Specimen] --> P[Portion] --> E[Extract] --> L[Library]
  R[Run] --> M[Run member]
  L --> M
  L --> I[Analysis input]
  A[Analysis] --> I
  A --> F[Result file]
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class I,M focus
```

Arrows point from the referenced row to the row carrying the key. For a result, join through analysis input. For an impact list, start with run member. The downstream design uses nine tables.

Working backward from the result yields two actual library inputs. Each leads through the same extract and portion to one specimen. A distinct-ID query returns one answer. A proof-aware system should retain both paths. A run inquiry instead starts with library membership and returns 96 or 384 specimens. A pure material-ancestry inquiry on that same run returns none.

### What changes across representations?

**FIG-19 / How does TapDB distinguish the attachment from its role?**

```mermaid
flowchart TD
  T[Tube template] --> U[Tube instance]
  F[Scan template] --> D[File instance]
  U --> A[Attachment claim] --> D
  U --> S[Primary claim] --> D
  A -.-> H[Revision evidence]
  S -.-> H
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class S focus
```

The two assertions have the same endpoints. Only the primary claim changes when the selection is withdrawn. The same lineage structure can also record an analysis input.

**FIG-20 / How do document references preserve a single identity?**

```mermaid
flowchart LR
  F[Scan] -->|Owner| T[Tube]
  M[Material] -->|Tube| T
  T -->|Observed| B[Kit 2]
  T -->|Intended| A[Kit 1]
  T -->|Original| S[Session]
  B --> P[Package]
  A --> P
  P --> S
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class T focus
```

This MongoDB design follows references from document to target. Arrays hold run and input references downstream. A different choice of embedding would give a different cost profile.

**FIG-21 / Which RDF properties may extend a placement path?**

```mermaid
flowchart LR
  A[Session root] -->|Narrower| C[Context descendant]
  B[Physical containment] -->|Narrower| C
  C -->|Inverse| D[Context ancestor]
  C -->|Transitive| E[Current descendants]
  F[Image] --> H[Has evidence]
  G[Tube scan] --> H
  H -->|Inverse| I[Evidence for]
  classDef focus fill:#DEEFF1,stroke:#00554F,color:#0B3856,stroke-width:2px
  class C focus
```

The GraphDB inference strategy can materialize broader relationships. File evidence, intended membership and original receipt cannot extend current containment. The paths strategy follows the qualifying predicates explicitly.

MongoDB ranked second by median on all 18 receiving questions and eight of nine downstream questions. The exception was the 384-specimen read. GraphDB inference ranked second there. The TapDB strategy was slowest when tracing a result to its specimen. Its greater flexibility on that query came with a measurable read cost.

## What were the individual query times?

Every latency cell reports **p50 / p95 in milliseconds** for 80 measured reads. IDs is the expected count of distinct results, including valid empty sets. SQL denotes the specialized PostgreSQL schema. TapDB includes the research rules. Paths and Inferred denote the two GraphDB repositories. Compare strategies within a row. Different questions return different amounts of work.

### Which received items were found?

P01 includes a package and kit. P02 starts at a loose kit, P03 at a loose tube and P04 at an unidentified loose tube. P05 has matching expectations. P06 swaps two tubes. P07 nests three packages and seven kits. B01 has two unfilled tubes.

| Question | IDs | SQL | TapDB | MongoDB | Paths | Inferred |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| P01 Tubes in session | 1 | 0.85 / 2.02 | 2.63 / 5.19 | 1.27 / 2.48 | 3.22 / 7.78 | 3.01 / 9.08 |
| P02 Top-level kits | 1 | 0.40 / 1.74 | 1.65 / 4.63 | 0.87 / 2.65 | 2.90 / 6.35 | 2.87 / 6.83 |
| P03 Loose tubes | 1 | 0.42 / 1.51 | 1.57 / 4.54 | 0.87 / 1.80 | 3.01 / 6.62 | 2.90 / 10.47 |
| P04 Physical parents | 0 | 0.42 / 1.72 | 1.55 / 2.99 | 1.07 / 2.24 | 2.96 / 5.34 | 2.98 / 6.10 |
| P05 Misplaced tubes | 0 | 0.89 / 2.38 | 3.32 / 8.94 | 1.37 / 3.20 | 3.66 / 11.63 | 3.49 / 8.51 |
| P06 Misplaced tubes | 2 | 0.93 / 2.12 | 3.31 / 6.97 | 1.40 / 2.21 | 3.83 / 12.00 | 3.76 / 8.58 |
| P07 All nested tubes | 8 | 0.97 / 1.99 | 2.64 / 5.65 | 1.44 / 3.03 | 3.56 / 10.71 | 3.42 / 8.18 |
| P07 Material in tubes | 8 | 1.05 / 2.96 | 4.14 / 10.96 | 2.77 / 8.53 | 3.72 / 9.97 | 3.31 / 8.37 |
| P07 Children of P2 | 4 | 0.41 / 1.26 | 1.62 / 4.32 | 0.83 / 2.09 | 2.69 / 7.24 | 2.94 / 8.00 |
| P07 Tubes inside K2 | 0 | 0.59 / 2.11 | 2.06 / 4.65 | 1.05 / 2.29 | 3.48 / 15.03 | 3.12 / 9.54 |
| B01 Material in tubes | 0 | 0.82 / 2.48 | 3.86 / 7.90 | 1.45 / 2.48 | 3.42 / 10.22 | 3.08 / 8.35 |

### Which records describe the tube now and at receipt?

| Question | IDs | SQL | TapDB | MongoDB | Paths | Inferred |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| NEST Scans on T1 | 2 | 0.40 / 0.89 | 1.63 / 4.32 | 0.83 / 2.33 | 3.12 / 5.62 | 2.96 / 7.98 |
| NEST Primary scan | 1 | 0.41 / 1.19 | 1.67 / 2.74 | 0.91 / 2.35 | 2.97 / 7.19 | 2.92 / 6.77 |
| NEST Container images | 2 | 1.15 / 2.58 | 4.04 / 8.91 | 1.66 / 3.04 | 3.50 / 11.00 | 3.30 / 8.02 |
| NEST Ancestors of T1 | 4 | 0.85 / 2.88 | 2.24 / 6.93 | 1.24 / 3.07 | 3.10 / 6.89 | 2.80 / 6.70 |
| MOVE A now | 1 | 0.75 / 1.37 | 2.68 / 4.93 | 1.23 / 1.89 | 3.20 / 7.53 | 2.93 / 6.78 |
| MOVE A originally | 2 | 0.43 / 1.23 | 1.67 / 4.15 | 0.90 / 1.22 | 2.97 / 8.31 | 2.90 / 6.07 |
| MOVE B now | 1 | 0.72 / 2.32 | 2.48 / 5.11 | 1.20 / 2.39 | 3.21 / 10.95 | 3.07 / 5.99 |

### Which materials and files were connected?

| Question | IDs | SQL | TapDB | MongoDB | Paths | Inferred |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Immediate source | 1 | 0.38 / 0.60 | 1.69 / 2.13 | 0.80 / 1.37 | 3.35 / 4.92 | 3.16 / 5.21 |
| All upstream materials | 3 | 0.63 / 0.97 | 2.23 / 3.29 | 1.10 / 1.36 | 3.64 / 6.30 | 3.17 / 5.08 |
| All downstream materials | 4 | 0.64 / 1.05 | 2.20 / 3.40 | 1.20 / 1.74 | 3.56 / 5.21 | 3.27 / 5.11 |
| Result to specimen | 1 | 0.91 / 1.24 | 7.67 / 12.15 | 1.34 / 2.17 | 3.92 / 6.88 | 3.52 / 5.00 |
| Libraries on a run of 96 | 96 | 0.48 / 0.76 | 1.89 / 2.76 | 1.05 / 1.57 | 3.69 / 5.75 | 3.70 / 5.43 |
| Libraries on a run of 384 | 384 | 0.71 / 0.94 | 2.84 / 4.29 | 1.59 / 1.90 | 4.86 / 7.60 | 4.85 / 6.55 |
| Specimens on a run of 96 | 96 | 1.17 / 1.69 | 5.49 / 7.42 | 3.64 / 4.29 | 6.85 / 12.16 | 4.54 / 6.06 |
| Specimens on a run of 384 | 384 | 1.69 / 2.06 | 10.03 / 11.10 | 12.61 / 14.46 | 15.57 / 23.36 | 7.29 / 10.71 |
| Material ancestors of a run | 0 | 0.65 / 1.04 | 2.15 / 3.01 | 0.95 / 1.40 | 3.48 / 5.13 | 3.16 / 4.77 |

Tracing a result to a single specimen took `7.67 ms` for TapDB versus `0.91 ms` for SQL at p50, and `12.15 ms` versus `1.24 ms` at p95. The relational query knew the exact intermediate tables. A new processing stage would change that query. A general traversal still needs the owner to declare how the new stage participates.

## What did the two untimed exercises establish?

| Exercise | Observed result | What remains unknown |
| --- | --- | --- |
| Extend the schema | One template, two reviews, two link types and 12 links across nine kinds. The physical schema was unchanged. All 232 prior relationships retained their revisions. | How much code or time a matched relational design would require. The extension used one owner and an existing mapped class. |
| Withdraw a scan selection | Both PostgreSQL designs preserved the attachments, attributed the change, replayed the same receipt and rejected a different stale edit. TapDB also checked both endpoint revisions. | Throughput, races, permission changes, full historical equivalence and how much code the second correction can reuse. |

The reads compared returned IDs. A claim about governed answers would require the same visibility, retained history, correction behavior and explanation for every strategy. The fixture covered shared runs and two paths to one specimen. It did not cover a true multi-source pool, a hidden intermediate, a remote outage or loss of history.

**Decision.** Use specialized SQL for known expensive reads. Keep TapDB where the team needs a common way to identify, correct and exchange relationships. Reconsider a second store if a measured workload needs reusable inference or RDF interchange after accounting for synchronization and correction costs. The study establishes neither lower lifetime cost nor production capacity.

The [engineering guide](../../why-tapdb.md) explains the proposed second correction and federation comparison. The [measurement table](latency.csv) includes separate and pooled setup statistics in milliseconds. The aggregate release supports comparisons at this precision. It does not include an executable harness or per-object data.
