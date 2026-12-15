# Relocate a quarantined PostgreSQL 16 source to Aurora 18.6

TapDB 18.0.3 accepts one final full backup and a live read-only proof of the
same quarantined source. The destination remains pinned to PostgreSQL 18.6,
Aurora 18.6.2 and its separate provider contract. Current application versions
can remain unchanged while the maintenance operators move the database.

1. Use the [original writer handoff](https://github.com/Daylily-Informatics/daylily-tapdb/blob/15.0.2.1.2/docs/writer-handoff.md)
   to stop issuance and create the final source contract under quarantine.
2. Complete the [full logical backup](service-readiness.md). It preserves the
   named schema. Inventory other schemas, databases, grants and external
   artifacts separately with their owners. Keep inactive and historical data
   under the same retention policy.
3. Follow [restore staging and apply](service-readiness.md) with a distinct
   source and destination control database for their respective servers.
   The destination configuration must connect to an existing database on
   the new cluster. Choose an explicit **new** database for import. Keep
   the original logical client, database name, schema, domain, registry
   and repository owner. Include the same evidence on both commands.
4. Supply `purpose=fenced_source_recovery`, the exact final `source_contract`,
   original absolute `source_receipts_dir` and immutable `recovery_family`
   in the recovery JSON. Supply the journal-bound `--quarantine-receipt`
   separately. Keep all original journals, including their head anchors,
   at the reviewed paths.
5. Obtain the reviewed `plan_fingerprint` from staging and include it on
   apply. A successful import leaves runtime principal binding pending.
   Preserve the service's tenant grants when binding runtime identities.

| Original source | Additional inputs for restore-plan and restore |
| --- | --- |
| Aurora PostgreSQL 16.13 | `--source-provider-contract` with the original writer identity and verify-full transport. The authenticated patch must match the journal. |
| Compose PostgreSQL 16.13 | `--source-provider-contract` with the original observer identity and `--source-observer-config` with the private read-only control login. The database owner remains the source operator. |
| Local PostgreSQL 16.16 | Use the sole original privileged owner. Omit both source provider and observer options. |

All three use `--source-config`, `--source-control-config` and a distinct
destination `--provider-contract`. The observer closes with the source
sessions before destination operations begin. A historical copy remains
ineligible to supply a writer. Do not release the source after cutover.
Before reversing a cutover, fence the replacement and reconcile its
committed changes, journal and allocations under owner review.
