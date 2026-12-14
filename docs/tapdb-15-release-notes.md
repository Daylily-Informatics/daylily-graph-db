# TapDB 15.0.0

**Breaking release for Python 3.12 and later.** Upgrade readers and database
bindings before you enable any new issuer. Installation leaves stored EUIDs,
registry selections, assignments and existing issuance profiles untouched.

[Upgrade procedure](upgrading-to-15.md) · [Operator migrations](operator-migrations.md) · [Recovery](backup-and-recovery.md)

## Pick an installation

| Use | Install | Included |
| --- | --- | --- |
| Python service, database operations or backup | `daylily-tapdb==15.0.0` | Meridian EUID 2.0.2, CLI Core 3.0.3 |
| Cognito administration | `daylily-tapdb[cli]==15.0.0` | Daycog 4.0.0 without a web server |
| Standalone or embedded GUI | `daylily-tapdb[gui]==15.0.0` | Cognito 4.0.0 with web and CLI support |
| Aurora management | `daylily-tapdb[aurora]==15.0.0` | AWS SDK and the core commands |

Select extras together when you need several. Rebuild the application lockfile.
A conflicting direct pin in the application must be reconciled before installation.

## What changes for callers

| Area | Required change |
| --- | --- |
| Identity | Look up the exact opaque key in authorized scope. Preserve the source specification, including historical 1.0.1 records. The 2.0.2 package implements the 2.0.0 wire contract. |
| Connections | Supply an explicit issuance profile and configure database owner and tenant grants independently. Reuse an engine within a target and credential policy. |
| Writes | Pass the authenticated actor and expected revision where required. Claims return the committed winner on replay. Preserve application-specific conflict handling. |
| References | Carry the target specification through forward and reverse lookup. Write a typed external reference and lineage. |
| Delivery | Save both claim token and attempt number. A stale completion returns false and cannot overwrite a newer worker's outcome. |
| Automation | Use root flags before the command, `db-config` for file management, and a single result document for supported JSON operations. |
| Web | Restart pending sign-ins. Native sign-in uses Cognito 4. A mounted host provides the verified actor and tenant via the host bridge. |

## Operational changes

- **PostgreSQL 16.13.** This is the only release test version and the
  default for new Aurora clusters. The default replaces 16.6. Installing
  the package does not upgrade an existing cluster.

- **Graph reads.** An ordinary record with flat metadata can be returned
  by search, exact detail and graph traversal without a `properties` member.
  Flat fields remain private. Malformed properties and copied relationship
  fields still produce a traversal boundary. Persist relationships as lineage.
- **Template selection.** An unavailable template now produces a scope
  diagnostic. A missing prefix error identifies a visible template with
  an incomplete definition. See [template allocation diagnostics](upgrading-to-15.md#template-allocation-diagnostics).
- **Prepare recovery first.** Use the supported migration and writer-fence procedure.
  Allow time, WAL and disk space for changes to populated audit and history
  tables. Review runtime privileges and reconnect clients after binding.
- **Separate reading from issuance.** Keep version 1 profiles in place while
  clients learn to read both contracts. Changing a writer requires its own
  approved grant, selected snapshot and transition plan.
- **Plan for retries.** Scoped template lookups prevent cross-database reuse.
  Graph traversal handles cycles and bounds page reads. Runtime settings
  use one database round trip. Inventory hashing processes ordered rows
  incrementally. The complete backup evidence still consumes memory and
  the existing inventory limits still apply.
- **Aurora qualification.** Live testing on an isolated Aurora PostgreSQL
  16.13 cluster is deferred to TapDB 16.0.0. The 15.0.0 community PostgreSQL
  suite cannot establish provider-specific authentication, role or recovery
  behavior. See [service readiness](service-readiness.md) before adoption.
- **Authentication.** The optional GUI supports native Cognito or a host
  session. Hosts own sign-in, session expiry, grants and logout. TapDB
  has no dependency on a particular host application or login broker.

For configuration examples and a migration sequence, follow the
[TapDB 15 upgrade guide](upgrading-to-15.md). If a migration stops,
reconcile the recorded attempt before retrying. Downgrading the wheel
cannot undo database changes.
