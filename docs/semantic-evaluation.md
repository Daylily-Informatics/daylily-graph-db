# When does a PostgreSQL projection pay for itself?

**Decision for this implementation.** Use the [owner-local semantic API](semantic-queries.md)
on demand. Keep projections and licensed GraphDB in the
[evaluation kit](../tools/semantic_evaluation/) only. A projection earns a
production role when equivalent visible answers survive corrections, the
measured read mix covers rebuild and ownership costs, and the service can
accept the observed freshness and recovery behavior. The
[local PostgreSQL comparison](studies/semantic-postgres/README.md)
measured complete reads and two withdrawals on demand. Projection costs
and the break-even volume remain unknown. No latency or cost target has been set.

## What evidence could change the decision?

| Observation | Implication for the decision |
| --- | --- |
| In the [local study](studies/object-graph/README.md), 384-specimen warm ID reads had medians of 1.69 ms for tailored SQL, 10.03 ms for the TapDB prototype, 15.57 ms for explicit GraphDB and 7.29 ms with inference. | Reuse may help wide reads. Try a fixed join before paying for persistent derived state. |
| [Result-to-specimen p95](studies/object-graph/README.md) was 1.24 ms for tailored SQL and 12.15 ms for the prototype. | A fixed path can exploit a known shape. Changing the shape requires new query code. |
| The study excluded proof, write cost, inference builds, correction, concurrent clients and federation. | Those timings cannot establish a current end-to-end winner. The projected PostgreSQL arm below has no historical measurement. |

**Current evidence.** On local PostgreSQL 16.14 the fixed query returned
visible paths faster than the semantic API for both workloads in both
orders. The [paired results](studies/semantic-postgres/timings.csv)
separate proof, commit and first current read from warm IDs. PostgreSQL 18.6
has separate functional evidence. Timings for that version, Aurora, the
projection and both licensed GraphDB arms remain unmeasured. The earlier
GraphDB Free measurements remain historical controls.

## Which facts support each answer?

**FIG-1 / Why can two paths support one specimen?**

```mermaid
flowchart LR
    R[First run] -->|inverse membership| L[First library]
    O[Other run] -->|inverse membership| M[Second library]
    F[Result] -->|output of| A[Analysis]
    A -->|used| L
    A -->|used| M
    L -->|derived from| E[Extract]
    M -->|derived from| E
    E --> P[Portion] --> S[Specimen]
    R -->|inverse membership| B[Unrelated library]
    A -. received only .-> B
    F -. placed at .-> H[Location]
    G[Different result] -. placed at .-> H
    G -->|produced by| T[Producer]
```

Each [generated group](../tools/semantic_evaluation/cases.py) contains 96 or
384 independent cases, two shared runs and two libraries per specimen.
A fixture position is a local array index. Only the factory assigns native
identities. The expected answers come directly from the case layout,
independently of the traversal program, SQL joins and SPARQL.

| Case | Required conclusion |
| --- | --- |
| CASE-1 • Shared run | The first run represents every visible member's specimen. A run has no material ancestors. Other run members cannot supply this result merely by association. |
| CASE-1 • Contribution | Follow output, actual input, extract, portion and specimen in order. A received library can be absent from the inputs. Two inputs can yield one specimen and two valid witnesses. Return one visible witness per distinct endpoint. |
| CASE-1 • Placement | Two results share a location. Placement alone establishes neither origin nor a common producer. Only the second result has the explicit producer in this example. |
| CASE-2 • Withdrawal | Withdraw the first actual input. The second witness still supports the same specimen. Withdraw the last input and the answer becomes empty. Both changes leave run membership intact. |
| CASE-2 • Restricted caller | Hide the second library of the first case and the first library of the last case. Impact falls to 95 or 383. The first withdrawal removes all visible support for the selected result. The last withdrawal has no visible delta for this caller. |
| CASE-2 • Direction and controls | Reverse membership only. Reject wrong versions and ambiguous rules. Bound cycles by node and program position. Partial or truncated reads cannot establish a complete answer. A missing historical seed cannot be inferred from today's object. |

The [case examples](../tests/test_semantic_evaluation.py),
[historical example](../tests/test_semantic_evaluation_history.py) and
[semantic contracts](../tests/test_semantic_queries.py) separate these
correctness questions from the timed read mix. They are source examples,
with no execution claim. A known authorized subset can be complete within
that subset. Unknown coverage must be marked incomplete. No example grants
visibility into a hidden intermediate or claims a historical semantic query.

## Where do the timers start and stop?

Every proof series uses the same native batch shape, caller policy, root
sequence and two [forward corrections](../tools/semantic_evaluation/native.py).
Use independent, equivalent starting databases for each arm. A single
client measures elapsed milliseconds with a monotonic clock. ID-only
questions use a separate series with the same seeded order, their own
warm-ups and no corrections. They never add cache warming to a proof series.

| Workload | Interval and acceptance |
| --- | --- |
| Whole-run impact | Request through the final authorized page, including transport, decoding, deduplication and an ordered witness per distinct visible specimen. All current readers return the complete set in one response. A first page alone never qualifies. |
| Individual provenance | Request through the visible ordered explanation for one sampled result. Each asserted hop carries its node, edge and revision evidence. The fixed fixture vocabulary supplies direction and version. |
| Correction | Measure apply through native commit acknowledgment, excluding preview. Then measure from acknowledgment through the first current, complete explanation, including any export and rebuild. Record first and final withdrawals separately. |
| Warm IDs | `impact_ids` and `provenance_ids` omit evidence. The public semantic API always returns evidence and therefore has no ID-only timing. Record this cell as unmeasured. |

Stop the clock once the actual answer is available. Public semantic reads
return ordered witnesses. Fixed SQL and the projection assemble them from
returned rows. GraphDB decodes SPARQL bindings and restores ordinal identities.
All answering work, including deduplication, is timed. Translation of the
public response to the comparison format, route checks and construction of
the independent answer key happen after the clock stops, including during
correction measurements. The report
separates partial, truncated, stale, incorrect-set and incorrect-evidence
outcomes. Their durations remain in the samples and cannot lower the
complete-answer percentiles. One post-commit observation gives an upper
bound on first visibility. If that observation is stale, the delay stays
unmeasured. An unchanged visible result gives `no_visible_delta`. There is
no background polling. Time starts when the client receives the native
writer's acknowledgment. The server commit timestamp remains unknown.

## What does each implementation actually measure?

| Arm | Read and refresh behavior | Boundary |
| --- | --- | --- |
| `semantic` | [Public Python API](semantic-queries.md) on one scoped read-only repeatable-read snapshot. Exact owner rules, typed roles and budgets. | Includes public proof metadata. No remote owner expansion. |
| `fixed` | [SQLAlchemy joins](../tools/semantic_evaluation/postgres.py) over active typed instances and lineage. One query carries visible matches between hops in materialized common table expressions, with RLS and explicit caller filters. | Knows all four or five hops in advance. No persistent derived state. |
| `projection` | [Export ordinal paths](../tools/semantic_evaluation/projection.py) from one native snapshot into an indexed, study-only PostgreSQL relation. Publish the new generation after commit. Rebuild after each correction. | Scoped source reads and separate study INSERT and SELECT logins on the same target. The build includes transfer, ordinal conversion, index maintenance and commit. No automatic policy-change handling. |
| `graphdb-off` | [Licensed GraphDB](../tools/semantic_evaluation/graphdb.py) with the empty ruleset and explicit SPARQL hops. | Scoped ordinal export only. No native TapDB identifiers leave the process. |
| `graphdb-on` | A separate licensed repository with `rdfsplus-optimized`. Inference computes transitive material ancestry. Full explanations still use explicit supporting assertions. | Fresh export and inference per generation. Incremental triple retraction and garbage collection are unmeasured. |

Authorization for the three materialized arms occurs during a scoped
build on a dedicated, otherwise idle target. Each generation belongs to
one caller policy. Rebuilding includes the cost of selecting visible facts.
Reads assume the same authorization through that generation. A change of
policy ends the trial. Neither materialization demonstrates concurrent
revocation. PostgreSQL study rows and GraphDB namespaces persist until
their respective owners retire them.

**Comparison eligibility.** Compare results within one deployment, one
visibility policy, one workload and one matched series. GraphDB is a
fixed-policy comparator only. Its client reaches a loopback repository,
whereas PostgreSQL reads use the configured database transport. An Aurora
writer round trip and a local GraphDB HTTP request have different network
costs. Report them as delivered-path measurements with placement stated.
Neither GraphDB arm is eligible for the PostgreSQL break-even calculation,
claims about production authorization, or a conclusion about incremental
retraction. Keep the projection and both GraphDB arms out of deployment.

Before durable adoption, a projection would need an owner, tenant, policy
revision, rule version and source checkpoint for every generation. A
withdrawal must invalidate each affected witness and preserve alternate
support. A stale generation must stop serving current answers. Measure the
cost of rebuilding after lost state and of catching up after a policy change.
The study includes the time to append and commit a complete generation.
Standby behavior, sustained storage growth and lifecycle costs are unmeasured.
Treat an apparent advantage as a reason to measure those costs.

## How is the optional study relation isolated?

The ordinary [runtime principal](service-readiness.md) retains its TEMP
denial and existing grants. The kit supplies **no DDL or grant operation**.
The operator owns the following contract on an isolated non-production
database. If it is unavailable, leave the projection unconfigured.

1. Use a private study schema distinct from the TapDB schema. The table
   for a full trial is `evidence_full`. A restricted trial uses
   `evidence_restricted`. Give each policy its own pair of study logins.
   The study owner retains table ownership and manages retirement.
2. Each study login needs CONNECT and schema USAGE. Limit the loader to
   INSERT on that policy's relation, and the reader to SELECT on it.
   Neither login needs access to TapDB objects, another policy, DDL,
   TEMP, UPDATE, DELETE or grants. Never supply operator or native runtime
   credentials as study logins.
3. Keep the relation append-only for the trial. All fields below are
   non-null. Use a B-tree on `(series, generation, policy, rule_version,
   question, root_ordinal, target_ordinal)`. Multiple witnesses may share
   the same endpoint, so this index is nonunique.

| Column | PostgreSQL type | Meaning |
| --- | --- | --- |
| `series`, `generation` | UUID | A new run and a new complete build within that run |
| `policy` | TEXT | The relation's one declared scope, `full` or `restricted` |
| `rule_version`, `question` | TEXT | Exact vocabulary and workload |
| `root_ordinal`, `target_ordinal` | INTEGER | Positions in this run's native creation batch |
| `proof` | JSONB | Ordered pairs of ordinal and observed revision, alternating node, edge, node |

The runtime reads authorized paths for both questions in one read-only
snapshot. The loader receives only ordinals and revisions. The process
keeps the identity map private. It detaches the previous generation before
the next build, publishes the next generation only after its transaction
commits and selects by series, generation, scope, version, question and root.
A failed rebuild leaves no current generation. These rules isolate study
queries. They do not replace the separate database privileges.

## How is an authorized study reproduced?

Use the source checkout with Python 3.12 or later and the exact TapDB
revision under study. The optional GraphDB arms require `httpx` from the
development dependencies. Aurora requires the `aurora` extra. Follow the
[native target and public deployment
descriptor instructions](../tools/db_loadtest/SETUP.md). Use an isolated
non-production runtime with an explicit tenant, assigned prefix, active
history epoch and seeded correction-receipt template. The evaluation
owner supplies a validator limited to the two generated input lineages.
An owner with another installed validator for that name cannot share the
evaluation registration.

**The measure command writes real objects, history and corrections.**
It never provisions or resets a target. Use absolute paths in the shell
variables, a fresh output file for each run, and public revision labels.
Keep configuration, operator credentials, issued identities and runtime
error logs private. For a new, empty local target, use the current CLI and
the [runtime principal procedure](service-readiness.md). Pick an assigned
application prefix for the pack. The seed command rejects prefixes reserved
for TapDB operations.

```sh
python -m tools.semantic_evaluation templates \
  --directory "$PACK_DIR" --prefix "$INSTANCE_PREFIX"
tapdb --config "$TARGET_CONFIG" db data seed -c "$PACK_DIR" --include-workflow
```

For this study the operator initialized the dedicated local cluster with
`pg init` and `pg start-local`, created the database with `db create`, then
planned and applied `db runtime-principal bootstrap`. The operator installed
the current schema with `db schema apply`, seeded core and study templates,
then planned and applied `db runtime-principal bind` with the same receipt.
Existing databases have a separate [migration procedure](operator-migrations.md).
The study does not qualify upgrading an existing writer.

Select one arm and one workload per invocation. A reproducible historical sampling pattern
uses eight warm-ups and forty measured rounds. Repeat independently with
the opposite arm order. Vary `--size` between 96 and 384 and `--scope`
between `full` and `restricted`. Keep deployment, client, kit, schema,
warm-ups, rounds and seed fixed across arms. Prepare independent fixtures,
policy descriptions and repositories in parallel. Serialize measurements
when runners, database compute, storage or GraphDB servers are shared.
Only isolated runner/backend pairs may overlap. Within a trial, preserve
the order of initial reads, first withdrawal, rebuild if needed, first
current proof, final withdrawal, rebuild if needed and final current proof.

```sh
python -m tools.semantic_evaluation measure \
  --arm semantic --workload proof --scope full --size 384 --rounds 40 --warmups 8 --seed 298307 \
  --config "$TARGET_CONFIG" --environment "$ENVIRONMENT" \
  --state "$PRIVATE_STATE" --out "$RESULT_JSON" \
  --client-revision "$CLIENT_REVISION" --schema-revision "$SCHEMA_REVISION" \
  --kit-revision "$KIT_REVISION"
```

Use `--workload ids` only for a separate warm-ID series with a fresh
output and isolated starting data. Keep `--workload proof` for the
correction and break-even measurements.

For `--arm projection`, add `--projection "$PROJECTION_SETTINGS"`.
The private JSON declaration names the preprovisioned study schema and
the two logins for this policy. For example,

```json
{
  "study_only": true,
  "schema_name": "evaluation_study",
  "scope": "restricted",
  "loader_user": "restricted_loader",
  "reader_user": "restricted_reader"
}
```

The example requires `--scope restricted`. Provide separate credentials
through `TAPDB_STUDY_LOADER_PASSWORD` and `TAPDB_STUDY_READER_PASSWORD`.
Only password logins are supported for these two roles. The study engines
use the configured native target's database, endpoint and transport,
including Aurora TLS settings. They have no independent target selector.
The native source continues using its own configured authentication.

For either GraphDB arm, add `--graphdb "$GRAPHDB_SETTINGS"`. Supply an
operator-authorized licensed loopback server and two dedicated repositories
with the indicated rulesets and explicit errors on query timeout. The
private JSON file declares integer `port`, exact `version`, `edition`,
`licensed` set to true, `auth` set to `none` or `bearer`, and distinct
repository names in `empty` and `rdfsplus_optimized`. Bearer authentication
uses `GRAPHDB_TOKEN`. The settings record the operator's license declaration.
The kit does not issue a license, install GraphDB, provision repositories,
change their settings or ship a GraphDB runtime dependency.

An omitted optional settings argument records `status=unmeasured` with
the reason and no samples, before opening a database or creating objects.
The unsupported semantic ID-only arm has the same disposition. A supplied
but malformed file, failed login or unavailable relation fails explicitly.
There is no alternate backend. Only missing declarations skip native
writes. A failed operation after setup begins can leave committed study data.

Each measured v2 output includes public deployment conditions, observed engine versions,
per-request outcomes and nearest-rank p50 and p95 in milliseconds. Retain
interrupted runs with their stage evidence. A single correction sample is
one observation. Do not interpret its p95 as a population estimate. Treat
setups as independent units and compare matched pairs before pooling.

## What is the break-even read volume?

For one period let `w` be the share of complete impact reads. The weighted
mean for an arm is `w × impact_ms + (1 − w) × provenance_ms`. No warm ID
times enter this calculation.

```text
saving_ms_per_read = demand_mean_ms − projected_mean_ms
extra_ms_per_period = full_builds × initial_build_ms
                    + corrections × mean(first_rebuild_ms, final_rebuild_ms)
break_even_reads = ceil(extra_ms_per_period / saving_ms_per_read)
```

This models serial work with equal frequencies of the two correction
shapes. Native commit work common to both arms cancels. Display the two
commit and freshness distributions separately. A nonpositive saving gives
no read-driven break-even. A missing visible transition, incomplete run
or wrong answer leaves the decision unmeasured.

For money, compute the same ratio independently in USD. Include additional
storage, fixed capacity, licensing and operational effort in
`extra_fixed_usd`. Add `full_builds × extra_per_build_usd` and
`corrections × extra_per_correction_usd`. Divide by the difference between
`demand_per_read_usd` and `projected_per_read_usd` for the same read mix.
Use marginal charges and avoid billing the same capacity twice. Latency
alone supplies no prices. A faster query on a fixed-price instance may save
no money.

The [offline calculation](../tools/semantic_evaluation/report.py) accepts
a JSON scenario with `period`, `impact_share`, `full_builds` and
`corrections`. An optional `usd` object contains the five monetary fields
above. Omit it when prices are unknown. Compare either `semantic` or
`fixed` with `projection` under identical recorded conditions using only
v2 proof-series reports. For the restricted fixture, the final withdrawal
has no visible delta, so the two-transition decision remains unmeasured.

```sh
python -m tools.semantic_evaluation break-even \
  --demand "$DEMAND_JSON" --projection "$PROJECTION_JSON" \
  --scenario "$SCENARIO_JSON" --out "$DECISION_JSON"
```

## How do local PostgreSQL and Aurora differ?

The [qualification pins](../daylily_tapdb/postgres_versions.py) are
PostgreSQL 18.6 and Aurora PostgreSQL 18.6.2. A pin is a requested target.
For each new series, use the highest compatible generally available Aurora
version offered for the selected region and deployment class. Compare its
[release record](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraPostgreSQLReleaseNotes/AuroraPostgreSQL.Updates.html)
with the deployed writer's reported patch and record the community minor
separately. Keep preview releases and incomparable patches in distinct
series. Missing availability or execution evidence remains unmeasured.

| Measurement | Local PostgreSQL | Aurora PostgreSQL |
| --- | --- | --- |
| Set reads | Record local transport, CPU, RAM, storage, buffer state and plans for fixed joins, frontier batches and scoped projection. | Keep runner and writer placement explicit. Separate network time and round trips from server work. Hold instance class or capacity mode, parameter groups and storage mode fixed. |
| Restricted search | Compare [supported search strategies](search-and-graph.md) under runtime RLS. Include rare, common and absent terms, early and final pages, heap fetches and optional GIN bytes. | Use the same data distribution and visibility. Capture writer waits, read I/O, cache and plan variation. A reader run is a separate experiment. |
| Writes | Compare native batches, single links, competing updates and correction commits. Record WAL bytes, locks and p95 by operation. | Add writer I/O, commit waits and capacity changes. Use the kit's supported counters. An unavailable WAL delta stays unknown. |
| Journal growth | Hold live rows fixed, increase closed history, and measure checkpoint lookup, appended bytes, elapsed time and peak memory. Preserve earlier records. | Separate client-side journal work from storage growth, retained history, backup charges and database round trips. Preserve the [native checkpoint contract](tapdb-19-release-notes.md). |
| Lag and recovery | Measure writer visibility, loss of the temporary generation, rebuild and owner-authorized restore to a separate target. | Separate writer visibility from reader replay, endpoint reconnection and authorized failover recovery. Record time to first complete current proof and any unavailable interval. |
| Cost | Include host occupancy, disk, backup, rebuild CPU and operator time. | Price the actual region, class or capacity units, storage, billed I/O, replicas, backup and transfer over the same period. Record the price date and source alongside the scenario. |

Use the existing [load-test workloads](../tools/db_loadtest/README.md)
and [matched-comparison method](../tools/db_loadtest/MATCHED.md) for
search, writes, concurrency and maintenance. These are distinct from the
single-client semantic runner. No failover, recovery, cost discovery,
cross-service queries or infrastructure actions occur in this package.
