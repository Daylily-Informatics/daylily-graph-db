# TapDB 15 documentation

[Quick start](../README.md) · [Release notes](tapdb-15-release-notes.md) · [Upgrade from 14.x](upgrading-to-15.md)

Start with your use case. The Python library, command line and web console
share one typed persistence model and one explicit database target.

| I want to… | Start here | Then read |
| --- | --- | --- |
| Understand a write | [Architecture](architecture.md) | [Identity and scoping](identity-and-scoping.md) |
| Model a domain | [Template packs](template-authoring.md) | [Runtime template authoring](runtime_template_authoring.md) |
| Assess or repair records | [Evidence and governance](architecture/evidence_vs_governance.md) | [Scope correction](reviewed_scope_correction.md) |
| Configure a service | [Runtime and CLI](runtime-and-cli.md) | [Readiness](service-readiness.md) |
| Upgrade an existing database | [Migration procedure](operator-migrations.md) | [Backup and staged recovery](backup-and-recovery.md) |
| Embed the console | [Host bridge and API](integration-and-embedding.md) | [GUI features and routes](tapdb_gui_inclusion.md) |
| Enable standalone sign-in | [Native Cognito](cognito-native-admin.md) | [Daycog operations](daycog.md) |
| Publish a discoverable graph | [Service discovery](consumer-discoverability-guide.md) | [DAG v2](dag_spec.md) |
| Reference a remote record | [Typed references and federation](external-references-and-federation.md) | [Saved queries and views](saved_queries.md) |

Earlier release notes and repository reviews describe the versions named
in their titles. Use the [15.0.0 upgrade procedure](upgrading-to-15.md)
for current configuration, reader compatibility and issuer transitions.
