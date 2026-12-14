# TapDB 15.0.1

This patch updates the documentation, tests, examples and benchmark tools.
The 15.0.0 library API, dependency pins, database schema and issuance
policy are unchanged. No database migration is needed from 15.0.0.
For an earlier major version, start with the [15.0.0 release notes](tapdb-15-release-notes.md)
and [migration guide](upgrading-to-15.md).

## Use the library

- Install with `python -m pip install "daylily-tapdb==15.0.1"`. The
  [quick start](../README.md#quick-start) uses a disposable PostgreSQL 16.13
  target and one explicit configuration from bootstrap through shutdown.
- Choose [native Cognito](cognito-native-admin.md) or a
  [verified host session](integration-and-embedding.md) for the optional GUI.
  Neither path requires a private login repository.
- Include the owning specification in exact [external-reference searches](consumer-discoverability-guide.md).
  Keep the historical declaration on existing keys.

## Changes for maintainers

The added regression tests cover historical keys, cross-version references,
authorization, singleton visibility, stale delivery claims and recovery
evidence. They also exercise the documented local examples.

The [benchmark kit](../tools/db_loadtest/README.md) replaces the raw SQL
generator and pgbench scripts. Run it separately on a dedicated target
with its own profile and tenant. Write workloads commit data. Keep native
receipts and operator inputs private when [sharing results](../tools/db_loadtest/PUBLISHING.md).
The release suite runs no stress workloads.
