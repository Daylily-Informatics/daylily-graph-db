# TapDB 18 documentation

[Install](../README.md#install) · [First transaction](../README.md#quick-start) · [Architecture](architecture.md) · [Upgrade to 18](tapdb-18-release-notes.md) · [Performance](performance.md) · [Benchmark data](../tools/db_loadtest/results/README.md)

Start with your use case. The Python library, command line and web console
share one typed persistence model and one explicit database target.

| I want to… | Start here | Then read |
| --- | --- | --- |
| Decide if a migration is needed | [Typed migrations](typed-migrations.md) | [Recovery](backup-and-recovery.md) |
| Page through recent history | [Query windows](query-windows.md) | [Search and graph](search-and-graph.md) |
| Size a connection pool | [Connection budget](performance.md#budget-connections-per-application-process) | [Worker allocation](runtime-and-cli.md#runtime-read-settings) |
| Investigate latency | [Debug timing](debug-timing.md) | [Growth and query plans](performance.md) |
| Compare recorded experiments | [Illustrated report (PDF)](../tools/db_loadtest/results/TapDB-benchmarks-2026-12.pdf) | [Measurements and hardware](../tools/db_loadtest/results/README.md) |
| Search lineage and properties | [Combined graph and JSONB search](combined-search.md) | [Authenticated service commands](service-cli.md) |
| Display a graph already loaded | [Read-only browser](graph-browser.md) | [Host contract](graph-host-contract.md) |
| Insert related records together | [Batch creation](bulk-creation.md) | [Object model](architecture.md) |
| Install and create a record | [Choose a package](../README.md#install) | [Complete first transaction](../examples/readme/20_python_api.py) |
| Understand a write | [Architecture](architecture.md) | [Identity and scoping](identity-and-scoping.md) |
| Model a domain | [Template packs](template-authoring.md) | [Runtime template authoring](runtime_template_authoring.md) |
| Assess or repair records | [Evidence and governance](architecture/evidence_vs_governance.md) | [Scope correction](reviewed_scope_correction.md) |
| Configure a service | [Runtime and CLI](runtime-and-cli.md) | [Readiness](service-readiness.md) |
| Upgrade an existing database | [Migration procedure](operator-migrations.md) | [Backup and staged recovery](backup-and-recovery.md) |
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

[Upgrade to 17.0.0](tapdb-17-release-notes.md) · [16.0.0 migration and historical copies](tapdb-16-release-notes.md) · [15.0.2 patch](tapdb-15.0.2-release-notes.md) · [15.0.1 patch](tapdb-15.0.1-release-notes.md) · [15.0.0 release](tapdb-15-release-notes.md) · [Upgrade from 14.x](upgrading-to-15.md)

Use the guide for the version being crossed. The [TapDB 18 adoption guide](tapdb-18-release-notes.md)
covers the current API and migration decisions. Earlier reviews and measurements
describe their named versions.
