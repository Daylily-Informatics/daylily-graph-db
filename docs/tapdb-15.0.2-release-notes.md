# TapDB 15.0.2

Upgrade from 15.0.0 or 15.0.1 without changing the database schema,
issuance assignments or runtime grants. For 14.x, use the
[major-version migration guide](upgrading-to-15.md).

## Runtime template creation

The editor uses the same JSON API as a direct client. When PostgreSQL
refuses a global template insert for the bound login, creation and applied
repository import return HTTP 403. The response explains the permission
problem without returning SQL or submitted values. Other SQL programming
errors keep their original classification.

Template definitions are shared within the governed owner scope. The host
administrator and runtime login each need the appropriate authority.
Instances retain the configured tenant. See [runtime template authoring](runtime_template_authoring.md)
for request fields and error handling.

## PostgreSQL 16.13 integration coverage

| Case | Behavior exercised |
|---|---|
| [Graph reads](https://github.com/Daylily-Informatics/daylily-tapdb/issues/113) | Authenticated search, detail and depth-one graphs handle stored flat templates and instances. Malformed metadata stops traversal. Typed references retain their target and lineage evidence. |
| [Takeover](https://github.com/Daylily-Informatics/daylily-tapdb/issues/114) | Compact inventory retains its finite limits, audit digest, catalog and counts through quarantine. The recovery family, sequence floors, journal and unresolved prior outcome remain available to the operator. |
| [Mounted administration](https://github.com/Daylily-Informatics/daylily-tapdb/issues/118) | A browser and a direct client create templates and instances with a scoped runtime login. Tests cover authenticated attribution, tenant scope, immutable versions, prefix assignments and permission refusals. |

These cases use disposable PostgreSQL databases. Consumer deployments,
live recovery, Aurora acceptance and the [capacity study](../tools/db_loadtest/README.md)
are separate activities. The benchmark kit runs only on request.
