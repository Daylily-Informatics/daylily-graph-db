# TapDB 15.0.2.1

This maintenance release keeps PostgreSQL 16.13, `meridian-euid==2.0.2` and the existing database schema. Installing it leaves ownership, tenant scope and issuance assignments unchanged.

## Migration and recovery

A Compose database owner can retain the target and control sessions while a separately configured administrator supplies read-only server evidence on the control database. Use `--observer-config` with the pinned provider contract and native writer fence. The owner still makes every change. The ordinary community and Aurora paths retain their existing rules.

[Operator instructions and required identity fields](https://github.com/Daylily-Informatics/daylily-tapdb/blob/15.0.2.1/docs/community-migration-observer.md)

## Typed reads

Typed lookups reuse SQL statement shapes while binding new values on every call. The new Python `read_objects` helper returns plain payloads in input order. It runs inline by default. For independent reads, opt in to threads with `max_workers` within the existing pool size. Each read has its own transaction. Keep reads that require pending edits on the original session.

The runtime constructor accepts an optional compiled query cache size and PostgreSQL work memory and parallel query settings. Defaults are unchanged. No process pool or cluster change is required. [Runtime examples](https://github.com/Daylily-Informatics/daylily-tapdb/blob/15.0.2.1/docs/runtime-and-cli.md#independent-reads-in-python)

## Qualification and rollout

Focused PostgreSQL 16.13 tests exercised schema migration, allocator advance, pre-closure refusal, interruption recovery, original access restoration, and concurrent reads with distinct attribution. The CLI migration committed and released its fence using a non-superuser owner. The 15.x patch has no new throughput measurement or live Aurora qualification.

Install with `python -m pip install "daylily-tapdb==15.0.2.1"`. For a client rollback, finish any active recovery using the original observer, remove the new optional API calls and settings, and restore the previous package pin. Package rollback does not reverse a migration. Service rollout and operator image publication remain separate.
