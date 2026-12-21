# TapDB 20.0.5 · Semantic lineage on PostgreSQL

**Which inputs actually contributed to a result?** Two records can share
a rack, a run or a file without one contributing to the other. TapDB lets a
service define that distinction once, as a versioned rule over typed
relationships. Python and HTTP clients can ask the same question and inspect
the records and revisions that support each answer.

When a link is corrected, the next read follows the remaining evidence.
That matters when a team has to decide which results need review, explain
why an answer changed, or tell an empty result from an incomplete search.
The records, history and rules stay with their owners. Local queries run
on PostgreSQL without a separate graph database.

[Read the 20.0.5 release notes](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/tapdb-20-release-notes.md) ·
[Define a rule and explain a result](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/semantic-queries.md) ·
[Upgrade from 19.x](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/semantic-adaptor-migration.md)

```bash
python -m pip install "daylily-tapdb==20.0.5"
```

**Available since 20.0.3** · Operators can [preserve a called sequence’s unused next reservation](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/preserved-reservations.md)
when the original committed advance and current frozen inventory agree.
For a first handoff after an owner rename, use the
[rename procedure](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/renamed-member-adoption.md).
An interrupted backup requires a separate recovery decision before resume.

**Before upgrading a database**, review which tenant logins can create
object references. Version 20 removes the separate enrollment command.
An explicit prior revocation stops migration for owner review.

<p align="center">
  <a href="https://github.com/Daylily-Informatics/daylily-tapdb/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/Daylily-Informatics/daylily-tapdb/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://pypi.org/project/daylily-tapdb/"><img alt="PyPI" src="https://img.shields.io/pypi/v/daylily-tapdb.svg"></a>
  <a href="https://pypi.org/project/daylily-tapdb/"><img alt="Python versions" src="https://img.shields.io/pypi/pyversions/daylily-tapdb.svg"></a>
</p>

<p align="center">
  <a href="https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/runtime-and-cli.md">Operate</a> ·
  <a href="https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/service-readiness.md">Prepare a service</a> ·
  <a href="https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/integration-and-embedding.md">Embed</a> ·
  <a href="https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/consumer-discoverability-guide.md">Discover</a> ·
  <a href="https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/external-references-and-federation.md">Federate</a> ·
  <a href="https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/template-authoring.md">Model</a> ·
  <a href="https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/backup-and-recovery.md">Recover</a>
</p>

**[Why use TapDB on PostgreSQL?](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/why-tapdb.md)** explains how a service
can correct a relationship while preserving both endpoints. The
[comparative study](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/studies/object-graph/README.md) reports 27 read
queries across purpose-built SQL, TapDB, MongoDB and GraphDB.

## Which kind of answer do you need?

| Question | Read | What the result establishes |
| --- | --- | --- |
| What records are connected? | [Graph traversal](docs/search-and-graph.md#choose-a-read) | Visible neighbors, subject to the requested bounds. |
| Which connected records have a particular property? | [Combined search](docs/combined-search.md) | Reachable records that also pass endpoint filters. |
| Which inputs contributed to this result? | [Semantic queries](docs/semantic-queries.md) | The inputs that meet the owner's rule, with one supporting path per result and a coverage statement. |

For a worked example, [compare run membership with material origin](docs/semantic-queries.md#how-does-run-membership-differ-from-origin)
and [show the evidence to a reviewer](docs/semantic-queries.md#how-can-a-client-present-the-evidence).
The [architecture](docs/architecture.md#how-does-a-recorded-fact-become-an-answer)
explains where interpretation, authorization and correction happen.

## Build a traceable record

A webhook can be delivered twice. Use an identity claim to keep one stored
event, attach its source through typed lineage, and put delivery work in
the same transaction. An operator can then trace the event back to the
actor, scope and revision that created it.

| When you need to… | Use | Start with |
| --- | --- | --- |
| Explain which inputs contributed to a result | An owner-defined rule and a revisioned path per visible result | [Semantic reads](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/semantic-queries.md) |
| Correct a mistaken input and retain its history | An authorized correction with a receipt | [Input corrections](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/input-corrections.md) |
| Determine whether a cross-service answer is complete | Per-owner revisions and explicit coverage | [Federated coverage](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/federated-coverage.md) |
| Import a record idempotently by business key | An explicit global or tenant identity claim | [Python API](#python-api) |
| Trace where an object came from | Directed lineage, revisions and audit evidence | [Object model](#object-model) |
| Connect records owned by different services | A typed external reference and a lineage edge | [External references](#canonical-external-references) |
| Explore a bounded graph | Authenticated search, exact lookup and traversal | [DAG v2](#discoverable-dag-v2) |
| Find matching specimens through intermediate objects | Bounded lineage plus JSONB predicates | [Combined search in 18](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/combined-search.md) |
| Reconstruct a transfer before and after a repair | Two local historical boundaries and typed evidence | [Specimen example](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/tapdb-18-release-notes.md#trace-a-specimen-at-two-boundaries) |
| Add an operator console | Native sign-in or a verified host session | [Embedding](#web-and-gui-embedding) |
| Prepare a database change | Explicit operator credentials, receipts and rehearsed recovery | [Operations](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/operator-migrations.md) |
| Upgrade the same database again or recover an interruption | Keep the original family and resume from its recorded stage | [In-place upgrade runbook](docs/in-place-upgrades.md) |

**First visit** · [Install](#install) → [Run the example](#quick-start) → [Design a template](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/template-authoring.md)  
**Existing service** · [Upgrade to TapDB 20](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/semantic-adaptor-migration.md) → [Service acceptance](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/service-readiness.md)

## What does a semantic rule add to a lineage graph?

A tube can share a rack with a specimen without contributing material to it.
To answer “Which specimens contributed to this pool?”, the owning service
defines a versioned rule that follows material contributions and excludes
placement and receipt records. TapDB evaluates that rule in PostgreSQL under
the caller's access policy. The answer names the rule, the visible origins
and a supporting path with revisions for each origin.

```mermaid
flowchart LR
    S[One specimen] -->|contributes| A[Portion A]
    S -->|contributes| B[Portion B]
    A -->|input| P[Pool]
    B -->|input| P
    R[Rack] -. placement only .-> A
```

There are two contribution paths and one origin. Correcting the first claim
leaves the second as support. Withdrawing the last removes the origin from
the current answer while preserving the recorded history. A witness proves
one path. To count contributions, enumerate the authorized input assertions.

Local reasoning stops at a typed reference to another owner. A separate,
authorized request can follow it. A strict federated query fails when required
evidence is unavailable. An explicitly partial query reports the gap.
Neither result authorizes a physical action.

### Which approach fits the question?

| Approach | Strength | Work the application still owns |
| --- | --- | --- |
| Fixed PostgreSQL tables and SQL | Fast, predictable joins and constraints for stable paths | Define history, correction rules and authorized proof for each question. |
| TapDB on PostgreSQL | Add typed objects and versioned questions over shared lineage, with an optional GUI | Define valid relationships, visibility and corrections. Rule interpretation and proof assembly cost time. |
| MongoDB | Embed data read together and traverse indexed document references | Model independent contributions, history and access across documents. |
| GraphDB with RDF and SPARQL | Share formal vocabularies and evaluate explicit or inferred paths | Map source revisions and visibility, then account for inference refresh and retraction. |

**How much did proof cost?** In the [local PostgreSQL 16.14 study](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/studies/semantic-postgres/README.md),
all 1,280 impact and provenance reads matched the expected visible answers.
For whole-run impact at 384 specimens with full access, median fixed SQL
latency was 8.30 and 9.45 ms in the two trial orders. The semantic API took
20.64 and 23.88 ms and returned additional rule metadata. A stable hot path
can merit a specialized query. Those timings establish no Aurora target.

The earlier [27-question comparison](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/studies/object-graph/README.md)
measured warm identifier sets. For the 384-specimen run, median latency was
1.69 ms for fixed SQL, 10.03 ms for the TapDB prototype, 15.57 ms for
GraphDB paths and 7.29 ms for GraphDB with inference already built.
Inference construction and correction freshness were outside that comparison.
GraphDB is a benchmark comparator. TapDB requires no second database engine.
See the [engineering guide](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/why-tapdb.md) for the full tradeoffs.

## What can a service do with TapDB 20?

The [migration guide](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/semantic-adaptor-migration.md) covers the
20.0.5 interfaces and the operator decisions they require. Use the
[headless API](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/api-host.md) with the same service contracts as the
optional GUI.

| Owner question | Contract |
| --- | --- |
| Which local assertions support this answer? | [Semantic reads and ordered witnesses](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/semantic-queries.md) |
| Which input changed, and what happens on retry? | [Guarded corrections](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/input-corrections.md) |
| Which services contributed to this result? | [Federated coverage and saved recall](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/federated-coverage.md) |
| How do I map a database, file or page into native objects? | [Import transactions](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/ingestion.md) and [reader definitions](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/source-readers.md) |
| Which writer holds an applied grant? | [Meridian grant lifecycle](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/grant-lifecycle.md) |
| When does a PostgreSQL projection pay for itself? | [Evaluation design and decision criteria](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/semantic-evaluation.md) |
| How fast are authorized proofs and corrections? | [Local PostgreSQL study and paired timings](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/studies/semantic-postgres/README.md) |

## Upgrading from 19.1

New instances require the highest version of their template family. The
selected definition must be active. An old or retired selection fails before
EUID allocation. Existing objects keep their original definitions and history.
See [version selection](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/template-authoring.md#creating-instances).

For TapDB 20, [review the writer policy](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/tapdb-20-release-notes.md#who-can-create-an-object-reference)
before installing the new SQL. A bound tenant writer with instance insert
access and the active reference template for its issuer can register a
canonical reference, even without prior enrollment. Existing references
retain their identities and audit history.

<details>
<summary>Earlier release changes and upgrade paths through 19.0.3</summary>

### TapDB 19.0.3

This patch restores the [read-only graph browser](https://github.com/Daylily-Informatics/daylily-tapdb/blob/19.0.3/docs/graph-browser.md)
from 18.0.1. Choose **Explore loaded lineage** to trace paths on an authorized
snapshot. Embedded hosts can load the model, renderers, browser and stylesheet
from one wheel. See the [host contract](https://github.com/Daylily-Informatics/daylily-tapdb/blob/19.0.3/docs/graph-host-contract.md).

The `cli` and `gui` extras accept `daylily-auth-cognito>=4.1.0`. Applications
can select a later compatible release in their own lockfiles. The base install
continues to work without Cognito.

`tapdb db migrate` transfers the service schema, installs the target SQL and
activates the selected issuer. For an already restored database use
`--internal-update-only`. To retain the source SQL and issuer use
`--skip-internal-update`. A format change needs explicit acceptance.
Existing identifiers retain their original spelling.

Read the [migration and recovery guide](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/tapdb-19-release-notes.md)
before switching operators. The recovery format breaks with version 18.

### TapDB 18.0.0

Read the [upgrade guide](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/tapdb-18-release-notes.md)
before adopting grouped reads, repair evidence or new migration plans.

Use [combined search](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/combined-search.md) to follow selected relationship
types and filter matching instances by nested properties. A nonmatching
intermediate object can lead to a match. Local reads stay local. A caller can
explicitly admit remote owners through the [federation client](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/combined-search.md#explicit-federation).
The admin console uses authenticated service operations. Its interactive state
is never a prerequisite for the [service CLI](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/service-cli.md).

### Upgrading through 17.0.0

**Check future EUIDs before upgrading.** A package or schema upgrade preserves
the selected issuer. Profile 1 still issues three-hyphen keys, including in
canonical mode. Profile 2 issues Meridian 2.0.0 keys with two hyphens. See
[format decisions and consent](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/identity-and-scoping.md#review-an-euid-format-change)
before changing a writer. The installed-wheel test exercises both v2 issuance
and historical reads on PostgreSQL 18.6.

**Does your service actually need a migration?** Start with a
[typed compatibility decision](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/typed-migrations.md). Compatible services
can skip apply. A reviewed nullable-column addition can skip full migration
verification inventories. Allocator protection and the recovery journal still apply.

| Task | TapDB 17 interface |
| --- | --- |
| Read a recent interval and keep stable page boundaries | [QueryWindow and audit pages](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/query-windows.md) |
| Find where time goes in a request | [Scoped timing and request groups](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/debug-timing.md) |
| Reduce search hydration and repeated graph work | [Search projections, graph traversal and optional trigram index](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/search-and-graph.md) |
| Create typed objects and their links in one transaction | [Batch creation](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/bulk-creation.md) |
| Allocate independent readers or tune a PostgreSQL session | [Runtime configuration](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/runtime-and-cli.md) |

Read [the 17.0.0 upgrade guide](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/tapdb-17-release-notes.md) before changing a pin.
TapDB 17 targets PostgreSQL 18.6 and Aurora PostgreSQL 18.6.2. Moving from
15.x on PostgreSQL 16.13 requires a separate [engine and data migration](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/tapdb-16-release-notes.md).
Existing 16.x users keep the same server targets. The
[community migration observer](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/community-migration-observer.md) supports
private Compose deployments. The [benchmark kit](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/tools/db_loadtest/README.md)
runs only when invoked.

Moving from 14.x? Read [Upgrading to TapDB 15](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/upgrading-to-15.md).

</details>

## Library and host configuration

Version 15 separates Meridian issuance policy from database ownership
and tenant access. Read exact stored keys under their original declarations.
TapDB pins `meridian-euid==2.1.0` with wire specification `2.0.0`.
Existing allocation profiles remain explicit. Installing the package never
activates a new issuer or migrates a database.

The CLI uses `cli-core-yo==3.0.3`. The base install includes database,
object and backup commands. Use `daylily-tapdb[cli]` to add [Cognito
administration](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/daycog.md) without installing the GUI. The `gui` extra
requires `daylily-auth-cognito[web,cli]>=4.1.0`.

Choose [native Cognito sign-in](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/cognito-native-admin.md) for a
standalone console or [host sessions](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/integration-and-embedding.md)
when the embedding service already authenticates users. The base library
requires no login service. The optional GUI works without any private
repository or shared sign-in broker. See the
[15.0.0 release notes](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/tapdb-15-release-notes.md) for upgrade order,
session changes and compatibility limits.

```mermaid
flowchart LR
  A[Python service] --> T[Typed TapDB operations]
  B[Operator CLI] --> T
  C[Native Cognito] --> G[TapDB GUI]
  D[Host session] --> G
  G --> T
  T --> S[Scoped PostgreSQL transaction]
  S --> O[Templates and objects]
  S --> L[Lineage and references]
  S --> H[Audit and outbox]
```

## Identity and authoring

TapDB requires an explicit issuance profile for every configured connection.
`canonical` retains the established per-kind prefixes; `single_prefix` issues
templates, instances, lineage, audit and core records through one governed
prefix. Existing EUIDs do not change. Object meaning comes from its native
template and mapped class, rather than from its allocation prefix.

The native Admin GUI authors templates and instances through the same published
runtime APIs available to clients. Template authoring uses the constrained
runtime account and preprovisioned allocation rights; it does not acquire an
operator account. Typed saved queries and independent DAG views use native
properties, lineage, permissions and revision history.

Read the [upgrade guide](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/upgrading-to-15.md),
[issuance configuration](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/identity-and-scoping.md),
[runtime authoring API](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/runtime_template_authoring.md),
[prefix discovery](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/identity-prefix-discovery.md) and
[saved-query/view API](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/saved_queries.md) before adopting this release.
Publication, deployment and live workflow acceptance are distinct outcomes;
source changes alone do not establish a successful service rollout.

## Writes and adoption

TapDB requires explicit human or service attribution for every domain write,
expected revisions for guarded mutations, and reviewed adoption of existing
databases. Audit history is append-only for constrained runtime roles. It does
not protect against database owners or superusers.

Read the [integrity and consumer handoff](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/tapdb-11-integrity.md)
before changing a service dependency. A package upgrade alone does not adopt
its database or authenticated writer paths.

## Why TapDB

TapDB is a reusable persistence substrate for services that need typed,
versioned objects with stable identifiers and authoritative relationships. It
provides templates, generic instances, immutable EUIDs, lineage, audit history,
transactional messaging records, and authenticated embeddable web surfaces.

TapDB is not an untyped graph database, workflow engine, or domain application.
The owning service defines business meaning and access policy. Relationships
belong in `generic_instance_lineage`; metadata may support display and search,
but never becomes the relationship authority.

## Install

Use Python 3.12 or newer. The base distribution includes the database CLI.
To install from source in a dedicated virtual environment, set
`TAPDB_SOURCE` to the absolute root of the 20.0.5 checkout and run
`python -m pip install -e "${TAPDB_SOURCE}[api,gui]"`.
To install TapDB 20.0.5 from PyPI, run the following command.

```bash
python -m pip install "daylily-tapdb==20.0.5"
tapdb --help
```

| Optional capability | Package selector |
| --- | --- |
| Cognito management without the GUI | `daylily-tapdb[cli]==20.0.5` |
| Reusable FastAPI routes | `daylily-tapdb[api]==20.0.5` |
| Standalone or embedded console | `daylily-tapdb[gui]==20.0.5` |
| Additional source readers for ingestion | `daylily-tapdb[ingestion]==20.0.5` |
| Aurora management with web support | `daylily-tapdb[aurora,gui]==20.0.5` |

Use a distinct config for each database and credential policy. The
[operator guide](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/operator-migrations.md) covers schema changes and
recovery. See [identity and scoping](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/identity-and-scoping.md) for
role assignments and historical profiles.

## Quick start

**Runnable from a source checkout.** Use a disposable local target and
PostgreSQL 18.6 tools on `PATH`. The example creates its own registries,
schema, operator and runtime roles. It uses a historical canonical profile
for the local example only. Start in a fresh shell at the checkout root.
Choose free ports and a new working directory.

```bash
source ./activate
export TAPDB_DOCS_WORKDIR="$(mktemp -d)"
export TAPDB_DOCS_CONFIG="$TAPDB_DOCS_WORKDIR/.config/tapdb/docs/demo/tapdb-config.yaml"
export TAPDB_DOCS_DB_PORT=15533 TAPDB_DOCS_UI_PORT=18911
export XDG_STATE_HOME="$TAPDB_DOCS_WORKDIR/state"

bash examples/readme/00_smoke.sh
bash examples/readme/10_bootstrap_local.sh
python examples/readme/20_python_api.py
tapdb --config "$TAPDB_DOCS_CONFIG" --json info
tapdb --config "$TAPDB_DOCS_CONFIG" pg stop-local
```

The Python example opens a scoped transaction, selects the webhook event
template and commits a typed instance. Its JSON output includes the
persisted `instance_euid` and `issuer_app_code`. Each run creates a new event.
The last command stops the local server and keeps its data under the
working directory. If you stop early, run that command before leaving.

- [Smoke script](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/examples/readme/00_smoke.sh) shows the installed CLI and library.
- [Local bootstrap](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/examples/readme/10_bootstrap_local.sh) provisions this isolated target.
- [First transaction](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/examples/readme/20_python_api.py) shows the complete connection and write.

For an existing installation, use `tapdb --config <path> ...` with the
selected config. Never run the example bootstrap on a service database.
The Python snippets below illustrate host integration. Supply the service’s
own actor, config, identity keys and authenticated request handlers.

Meridian 2.1.0 references [Meridian Registry 0.3.2](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/governance-authorization.md).
It describes allocation policy. A public site entry alone cannot authorize an
application. Use the approved local snapshots and holder-granted assignments
documented in the [upgrade guide](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/upgrading-to-15.md).


## Object model

TapDB stores four primary kinds of durable facts:

| Fact | Authority |
|---|---|
| Object shape and version | `generic_template` |
| Persisted typed object | `generic_instance` |
| Object-to-object relationship | `generic_instance_lineage` |
| Actor-attributed change evidence | `audit_log` |

A semantic answer is computed from these facts in a scoped read. An
inferred conclusion creates no new row. If the question is important
enough to drive a decision, preserve the response and the version of the
rule used with that decision.

All runtime PostgreSQL access installs schema, config identity, domain, owner,
tenant, actor, and global-row policy together inside the transaction. Row-level
security is forced on protected tables. Runtime roles with `SUPERUSER` or
`BYPASSRLS` are rejected. Schema apply and receipt-bound migration also revoke
`CREATE` on the managed TapDB schema from `PUBLIC` and its runtime role, while
leaving runtime DML grants unchanged. Schema operators must use the distinct
migration connection role; application startup, reads, and writes must never
create schema objects, including through `CREATE TABLE IF NOT EXISTS`.

### Adopting database privileges

The receipt-bound runtime-principal bind revokes database `TEMP`
from `PUBLIC` and the configured runtime principal. When the reviewed plan shows
that revocation would remove the operator's pre-existing effective `TEMP`, it
records an explicit operator preservation grant. This database-wide change also
affects other roles that relied on `PUBLIC TEMP`; applications that need
temporary objects require an explicit design change. Service adoption must close
and recreate existing runtime sessions because TapDB does not terminate them or
claim that existing temporary objects were removed. The qualified
managed-allocator resolution remains required defense in depth.

### Bundled templates

The core pack includes these substrate types. Federated references have separate template versions for the two supported target contracts.

| Category / type / subtype | Purpose |
|---|---|
| `actor/user/system` | Optional bundled GUI/auth user actor; not a universal business primitive |
| `set/generic/generic` | Generic set |
| `governance/validator/definition` | Validator definition |
| `governance/terminology/set` | Terminology set |
| `governance/relationship/constraint` | Lineage constraint |
| `governance/position/scheme` | Position scheme |
| `evidence/repair/record` | Explicit repair evidence |
| `reference/external_identifier/tapdb_object` | Create with 3.0 for Meridian 2.0.0 targets. Reuse existing 2.0 references to historical 1.0.1 targets. |
| `reference/external_identifier/opaque` | Scoped non-federated external identifier |
| `reference/annotation/generic` | Evidence about an external reference |
| `governance/correction_receipt/generic` | Correction receipt |
| `query/saved/generic` and `view/dag/generic` | Saved query and separately versioned DAG view |
| `message/webhook/event` | Transactional webhook event |

Application-specific templates belong in the consuming repository and are
loaded explicitly. Core and consumer packs cannot silently override one
another.

The database operator materializes the exact installed core definitions inside
each configured owner scope, allowing that owner's constrained runtime to use
typed XRF/SYS/MSG objects without owning TapDB's reserved prefixes. A copied
path or modified client-authored template cannot unlock reserved-prefix
seeding.

## Python API

Keep each runtime connection bound to one target and credential policy. Supply the
approved issuance profile and the authenticated invocation's attribution.
Keep the current tenant and any additional tenant grants explicit. The caller
owns the transaction. Natural identity claims are atomic and distinguish a
new object from an idempotent replay.

This local PostgreSQL example uses the service's runtime URL, its resolved
`cfg` from `get_db_config` and an authenticated `actor`. Put application startup
under `if __name__ == "__main__":` when using spawned readers.

```python
from daylily_tapdb import (
    IdentityScope,
    InstanceFactory,
    TAPDBConnection,
    TemplateManager,
)
from daylily_tapdb.performance import runtime_options
from daylily_tapdb.services.object_operations import ObjectSelector, get_object

connection = TAPDBConnection(
    db_url=runtime_url, db_user=cfg["user"], engine_type=cfg["engine_type"],
    app_username=actor.actor_subject, attribution=actor,
    domain_code=cfg["domain_code"], owner_repo_name=cfg["owner_repo_name"],
    config_identity=cfg["config_path"], schema_name=cfg["schema_name"],
    issuance_profile=cfg["issuance_profile"], tenant_id=cfg["tenant_id"],
    additional_tenant_ids=tuple(cfg["additional_tenant_ids"]),
    allow_global_rows=cfg["allow_global_claims"],
    pool_size=8, max_overflow=0, **runtime_options(cfg),
)
domain_code = cfg["domain_code"]
manager = TemplateManager()
factory = InstanceFactory(manager, domain_code=domain_code)

with connection.session_scope(commit=True) as session:
    claim = factory.claim_instance_by_identity(
        session,
        template_code="message/webhook/event/1.0/",
        identity_key=event_identity_key,
        name="Webhook event",
        scope=IdentityScope.GLOBAL,
        properties=event_properties,
        command_evidence={"source": "consumer"},
    )
    persisted_euid = claim.instance.euid
    selector = ObjectSelector(record_type="instance", euid=persisted_euid)
    current = get_object(session, selector)

# The write has committed. This read opens a separate transaction.
committed = connection.read_object(selector)
```

Use `get_object(session, selector)` when a read depends on pending writes or
the caller's snapshot. Use `connection.read_object(selector)` for independent
reads of committed data. Both return plain payloads. A later commit can
change what the second read sees. Close the connection at service shutdown.

Independent reads size themselves automatically unless you supply an
`ExecutionConfig`. The caller shares the connection pool with any child
processes. See [pool sizing and transaction tuning](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/runtime-and-cli.md#runtime-read-settings)
and [the opt-in comparison](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/runtime-and-cli.md#compare-independent-reads).

Any replay of the same identity key returns `EXISTING` and the stored winner.
TapDB does not compare consumer payload fingerprints. A race-safe consumer first claims or reads the committed stored winner, then compares its
client-owned fingerprint and returns its own divergent-payload `409` without
creating a second receipt. The claim API requires an already-active transaction
and never commits or rolls back its caller's transaction.

## Canonical external references

TapDB has one external-reference model and one writer. A local source points
through persisted lineage to a shared, typed `XRF` object. A federated target
names an exact TapDB service and an EUID that service actually persisted; an
opaque target names a non-expandable external identifier such as a DOI or PMID.

```python
from datetime import UTC, datetime

from daylily_tapdb.external_references import (
    ExternalLinkSpec,
    ExternalReferenceService,
    TapDBObjectTarget,
)

target = TapDBObjectTarget(
    target_service_id="atlas",
    target_object_euid=remote_object_euid,
    target_euid_spec_version=remote_spec_version,
    target_object_kind="analysis",
)
spec = ExternalLinkSpec(
    target=target,
    relationship_type="references",
    assertion_authority="catalog-sync",
    asserted_at=datetime.now(UTC),
    assertion_provenance=sync_receipt,
)

with connection.session_scope(commit=True) as session:
    source = load_source_in_this_session(session)
    outcome = ExternalReferenceService(session).attach(
        source, spec, expected_source_revision=source.record_revision,
        expected_lineage_revision=None,  # Expects no existing association.
    )
```

`attach`, `detach`, authority-scoped `reconcile`, `list_for_source`, and
`find_sources` all participate in the caller's transaction. Replays reuse the
same reference and lineage; reactivation keeps the lineage UID and EUID.
Applications still own remote validation, credentials, synchronization,
business status, and fleet configuration.

There is no URL-bearing reference shape, metadata-derived edge, generic XRF
writer, or legacy GUI writer. Use the
[`external-reference and federation guide`](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/external-references-and-federation.md)
for scopes, failure modes, reverse lookup, migration guidance, and complete API
examples.

## Discoverable DAG v2

Hosts mount the authenticated v2 contract atomically. A failed mount publishes
no advertisement and registers no partial routes:

```python
from fastapi import FastAPI

from daylily_tapdb.web import DagV2Limits, mount_tapdb_dag_surfaces

app = FastAPI()
result = mount_tapdb_dag_surfaces(
    app,
    config_path="/abs/path/to/tapdb-config.yaml",
    service_id="catalog-api",
    display_name="Catalog API",
    auth_dependency=require_service_or_user,
    limits=DagV2Limits(
        max_depth=6,
        max_nodes=500,
        max_search_page_size=100,
    ),
)
if not result.mounted:
    raise RuntimeError(f"DAG v2 unavailable: {result.reason}: {result.diagnostic}")
```

The mount exposes:

- `GET /api/dag/manifest`
- `GET /api/dag/v2/object/{euid}` for exact ownership lookup
- `GET /api/dag/v2/data` for bounded native traversal
- `GET /api/dag/v2/search` for bounded opaque-cursor discovery

Every route requires auth. The immutable `service_id` must exactly match fleet
registration. Search results are discovery candidates, not ownership proof;
consumers confirm ownership with exact lookup. Graph responses include a
revision, snapshot time, presentation metadata, effective limits, and explicit
truncation. DAG v2 projects only outbound typed references backed by a
persisted external-reference object plus lineage, and it never fetches a remote
v2 service on the caller's behalf.

Exact external-reference search is part of the same endpoint. Supply either
`external_service_id`, `external_object_euid` and the owner’s
`external_euid_spec_version`, or
`external_namespace`, `external_kind`, and `external_value`; an optional
`external_relationship_type` narrows either group. Incomplete or mixed groups
fail with `422`.

`daylily_tapdb.federation.DagV2FederationClient` composes authenticated DAG-v2
services for Kahlo-style global search and visualization. The application
provides an exact service inventory and its authenticated transport; TapDB
validates manifests, namespaces IDs as `service_id::euid`, follows canonical
references under hard limits, and returns per-service receipts and unresolved
boundaries. TapDB does not discover endpoints, own credentials, forward auth,
retry aliases, or fall back to another protocol.

See the runnable request flow, eligibility reasons, adoption checklist, and
anti-patterns in the
[`consumer discoverability guide`](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/consumer-discoverability-guide.md).

## Web and GUI embedding

`daylily_tapdb.gui` is the only TapDB web implementation. Its standalone and
embedded forms share the same auth/account, overview, search, template,
object, lineage, repair, audit, inventory, readiness, Meridian, metrics,
runtime, backup/recovery, and graph features. The graph explorer retains
search, filters, layouts, neighborhood and lineage gestures, detail inspection,
JSON export, and Mermaid export; it consumes canonical DAG v2 only.

`TapdbHostBridge` supplies host identity, navigation, and styling without
giving TapDB authority over application policy:

```python
from fastapi import FastAPI

from daylily_tapdb.gui import create_tapdb_gui_app
from daylily_tapdb.web import TapdbHostBridge

app = FastAPI()
tapdb_gui = create_tapdb_gui_app(
    config_path="/abs/path/to/tapdb-config.yaml",
    host_bridge=TapdbHostBridge(
        auth_mode="host_session",
        service_name="catalog-api",
        app_name="Catalog API",
        resolve_user=resolve_host_user,
        login_url="/login",
    ),
)
app.mount("/tapdb", tapdb_gui)
```

Implement `resolve_host_user` using your authenticated session. Include the
stable `actor_issuer` and `actor_subject`, the authorized tenant and the
user's role. The [host example](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/integration-and-embedding.md) shows
the complete mapping. An email address alone cannot authorize writes.

## Development and release checks

```bash
python -m pytest tests/ -q --tapdb-config "${TAPDB_TEST_CONFIG:?select an isolated test configuration}"
ruff check daylily_tapdb admin tests
ruff format --check daylily_tapdb admin tests
mypy
bandit -c pyproject.toml -r daylily_tapdb admin
python -m build
```

[Release CI](.github/workflows/ci.yml) runs the complete suite on
**PostgreSQL 18.6** with local documentation examples and branch coverage.
The service and disposable fixtures use that same version. This branch targets
**Aurora PostgreSQL 18.6.2** separately. RDS identifies the compatible engine
as `18.6`. The writer must report `18.6.2` during protected operations.
A community suite result alone cannot establish Aurora acceptance.

The published 15.0.2 release was tested on PostgreSQL 16.13. Use that
version as the source of the [migration rehearsal](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/service-readiness.md).
Installing the library does not upgrade an existing database.

Release checks include Ruff, mypy, Bandit, detect-secrets, package metadata,
schema and migration assets, and installed core and GUI wheels.
Every retained test must pass.
Coverage includes branches. CI requires at least 90% overall and at least
70% for each changed production Python module. The scoped mypy targets
are listed in `pyproject.toml`.

Database acceptance covers the reviewed
database ACL, `PUBLIC` and runtime `TEMP` revocations, any explicit operator
`TEMP` preservation grant, and effective `TEMP=false` from a newly created
runtime session.

## Documentation

The [source documentation index](docs/README.md) follows this checkout.
Use the [20.0.5 release guide](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/tapdb-20-release-notes.md)
for the published package.

[Browse the task index](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/README.md) or [run an opt-in capacity study](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/tools/db_loadtest/README.md) on a dedicated database. The study is separate from release CI.

- [`docs/architecture.md`](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/architecture.md): structural model and write path
- [`docs/identity-and-scoping.md`](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/identity-and-scoping.md): EUID, tenant,
  domain, owner, and runtime scope
- [`docs/template-authoring.md`](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/template-authoring.md): consumer template packs
- [`docs/runtime-and-cli.md`](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/runtime-and-cli.md): explicit-target operation
- [`docs/service-readiness.md`](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/service-readiness.md): inventory, principal,
  recovery, migration, final-floor, and service-acceptance prerequisites
- [`docs/integration-and-embedding.md`](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/integration-and-embedding.md): GUI and API embedding
- [`docs/consumer-discoverability-guide.md`](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/consumer-discoverability-guide.md): DAG v2 federation contract
- [`docs/external-references-and-federation.md`](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/external-references-and-federation.md): canonical XRF lifecycle, federated search/graph composition, and tagged-consumer migration map
- [`docs/backup-and-recovery.md`](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/backup-and-recovery.md): backup and staged recovery
- [Cognito administration](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/daycog.md) and [native GUI login](https://github.com/Daylily-Informatics/daylily-tapdb/blob/20.0.5/docs/cognito-native-admin.md)
