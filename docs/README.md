# TapDB documentation

**TapDB 20.0.5** · [Semantic lineage and breaking changes](tapdb-20-release-notes.md) · [Upgrade from 19.x](semantic-adaptor-migration.md) · [Write a semantic rule](semantic-queries.md) · [Show a reviewer the evidence](semantic-queries.md#how-can-a-client-present-the-evidence)

Which inputs contributed to a result, and which merely shared a location?
The owning service defines the rule. TapDB returns a visible supporting
path for each answer and tells the caller whether coverage is complete.
Start with the [two-path example](tapdb-20-release-notes.md#why-might-a-result-stay-in-the-answer-after-a-correction).

[Quick start](../README.md) · [Upgrade to 17.0.0](tapdb-17-release-notes.md) · [16.0.0 migration and historical copies](tapdb-16-release-notes.md) · [15.0.2 patch](tapdb-15.0.2-release-notes.md) · [15.0.1 patch](tapdb-15.0.1-release-notes.md) · [15.0.0 release](tapdb-15-release-notes.md) · [Upgrade from 14.x](upgrading-to-15.md)

Start with your use case. The Python library, command line and web console
share one typed persistence model and one explicit database target.

| I want to… | Start here | Then read |
| --- | --- | --- |
| Explain a result or follow its supporting path | [Semantic queries](semantic-queries.md) | [Headless HTTP API](api-host.md) |
| Replace a disputed input and preserve the record | [Input corrections](input-corrections.md) | [History and integrity](tapdb-11-integrity.md) |
| Understand gaps across owners | [Federated coverage](federated-coverage.md) | [Combined search](combined-search.md) |
| Trace imported data back to its source | [Ingestion](ingestion.md) | [Source readers](source-readers.md) |
| Evaluate the cost of returning evidence | [PostgreSQL measurements](studies/semantic-postgres/README.md) | [Evaluation design](semantic-evaluation.md) |
| Choose a persistence model | [Why use TapDB on PostgreSQL?](why-tapdb.md) | [Comparative study and timings](studies/object-graph/README.md) |
| Understand what a visible connection establishes | [How a recorded fact becomes an answer](architecture.md#how-does-a-recorded-fact-become-an-answer) | [Choose a read operation](search-and-graph.md#choose-a-read) |
| Decide if a migration is needed | [Typed migrations](typed-migrations.md) | [Recovery](backup-and-recovery.md) |
| Page through recent history | [Query windows](query-windows.md) | [Search and graph](search-and-graph.md) |
| Investigate latency | [Debug timing](debug-timing.md) | [Benchmark kit](../tools/db_loadtest/README.md) |
| Insert related records together | [Batch creation](bulk-creation.md) | [Object model](architecture.md) |
| Install and create a record | [Choose a package](../README.md#install) | [Complete first transaction](../examples/readme/20_python_api.py) |
| Understand a write | [Architecture](architecture.md) | [Identity and scoping](identity-and-scoping.md) |
| Model a domain | [Template packs](template-authoring.md) | [Runtime template authoring](runtime_template_authoring.md) |
| Assess or repair records | [Evidence and governance](architecture/evidence_vs_governance.md) | [Scope correction](reviewed_scope_correction.md) |
| Configure a service | [Runtime and CLI](runtime-and-cli.md) | [Readiness](service-readiness.md) |
| Upgrade an existing database | [Migration procedure](operator-migrations.md) | [Backup and staged recovery](backup-and-recovery.md) |
| Upgrade the same primary again | [In-place upgrade runbook](in-place-upgrades.md) | [Recover an interrupted operation](in-place-upgrades.md#how-do-we-recover-an-interrupted-operation) |
| Migrate with a separate Compose administrator | [Community migration observer](community-migration-observer.md) | [Owner and control sessions](operator-migrations.md) |
| Embed the console | [Host bridge and API](integration-and-embedding.md) | [GUI features and routes](tapdb_gui_inclusion.md) |
| Enable standalone sign-in | [Native Cognito](cognito-native-admin.md) | [Daycog operations](daycog.md) |
| Publish a discoverable graph | [Service discovery](consumer-discoverability-guide.md) | [DAG v2](dag_spec.md) |
| Reference a remote record | [Typed references and federation](external-references-and-federation.md) | [Saved queries and views](saved_queries.md) |
| Measure a dedicated backend | [Opt-in benchmark kit](../tools/db_loadtest/README.md) | [Publish aggregates](../tools/db_loadtest/PUBLISHING.md) |

## Reader, writer and operator boundaries

1. Read the stored key and its original specification together.
2. Make writes with a verified actor, explicit tenant scope and approved issuer.
3. Plan schema changes, recovery and new issuance independently. A client install changes none of them.

## Earlier releases

Use the [19-series recovery guide](tapdb-19-release-notes.md) for the
operator procedure and the [18.0.0 release notes](tapdb-18-release-notes.md)
for earlier changes to combined search and service commands. Follow the
[20.0.5 migration guide](semantic-adaptor-migration.md) for current adoption.
