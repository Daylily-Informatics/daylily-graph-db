# TAPDB Architecture

This document describes the `daylily-tapdb` repository. The Python import package is `daylily_tapdb`.

TapDB persists typed objects, relationships and audit evidence for Python
applications. Each client owns its business rules, authenticated principal
and access decisions. TapDB applies those decisions within the configured
database, owner and tenant scope.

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

## Write Path

The typical write path looks like this:

```mermaid
sequenceDiagram
    autonumber
    participant App as CLI or Python code
    participant TM as TemplateManager
    participant IF as InstanceFactory
    participant DB as PostgreSQL / TAPDB schema

    App->>TM: resolve template code
    TM->>DB: SELECT generic_template
    App->>IF: create_instance(...)
    IF->>DB: INSERT generic_instance
    DB-->>IF: uid, euid, timestamps, scoping columns
    IF->>DB: INSERT generic_instance_lineage (when relationships are created)
    DB-->>DB: audit_log trigger records change history
    App->>DB: enqueue_event(...) when a message is needed
    DB-->>DB: outbox_event / outbox_event_attempt record delivery state
    App->>DB: receive_message(...) when an inbound message arrives
    DB-->>DB: inbox_message records receipt and processing state
```

That path is intentionally explicit. TAPDB does not hide relationships inside JSON blobs, and it does not silently promote app-specific semantics into the substrate.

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

## What TAPDB Is Not

TAPDB is not:

- a domain-specific workflow engine
- a generic event bus
- a replacement for application business logic
- a UUID system
- a place to encode domain meaning into EUID strings

That separation is what makes the substrate reusable. Bloom, or any other client repo, can build a rich domain model on top without forcing TAPDB to become the domain itself.
