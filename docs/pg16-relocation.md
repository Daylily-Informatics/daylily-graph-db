# Relocate a quarantined PostgreSQL 16 source to Aurora 18.6

TapDB 18.0.4 accepts one final full backup and a live read-only proof of the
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

## Eckman owner change during isolated relocation

For the approved Eckman move only, the original Compose 16.13 operator
is `eckman_app_operator` and the Aurora operator is `dayhoff`. Both run
against the same logical `eckman_tapdb` database and schema in domain `M`.
The new database must be absent on `dayhoff-day-tapdb18` in `us-west-2`.
The destination maintenance config points at the existing control
database. The plan reads its catalog as the authenticated operator in
a read-only transaction. It does not require an installed service schema.

1. Keep the original source credentials, separate observer, source
   contract, recovery family, quarantine receipt and destination provider
   contract. Add `--map-eckman-operator eckman_app_operator:dayhoff` to
   `tapdb backup restore-plan` with `--mode isolated --target-database eckman_tapdb`.
2. Use the fingerprint from the successful plan after reviewing its
   proposed owner transfer. Supply the same option and evidence on
   `tapdb backup restore`. Omitting or changing the pair invalidates
   the reviewed mapping. PostgreSQL's `--role` cannot remap policy recipients.
3. The operator selects the archive entries using the native table of
   contents. A single import transaction recreates only the evidenced
   `tapdb_operator_access` policies for the new owner. A failed renderer
   or policy statement leaves the import uncommitted. Keep the isolated
   database and recovery journal for native recovery on any failure.

The journal records both owners and the affected tables. The original
archive, row values and source evidence remain unchanged. Comparison
allows the exact table owner and canonical operator grantee change only.
The existing audit, policy, sequence, quarantine and runtime binding
requirements still apply. No runtime users or grants are mapped.

## Private transport for an isolated local source

The 18.0.4 operator supports `--source-local-socket-dir` on both
`backup restore-plan` and `backup restore`. It is limited to a local
PostgreSQL 16.16 source and control database on the original
`localhost:5432`. Both must have the same original privileged owner.
Supply the identical absolute directory on both invocations. Changing it
changes the reviewed plan fingerprint. Other engines, alternate endpoints,
source observers and source provider exceptions remain ineligible.

The owning service supplies a private mode 0700 directory and a mode 0600
Unix socket named `.s.PGSQL.5432`. Both belong to the unprivileged restore
operator. The service supplies the relay inside the isolated source network
namespace only during the proof. It must forward only to the source's original
loopback TCP endpoint and retain no authentication material. No host TCP
listener or general network route is required.

TapDB uses that transport exclusively for the two read-only live proof
sessions on the original control and source databases. The declared
operator, logical and physical identity checks, both quarantine checks,
family, audit and allocator evidence are unchanged. A direct PostgreSQL
Unix socket cannot prove the original TCP address and port. If the private
relay is absent or rejected, the proof fails. There is no automatic switch
to local TCP. The Aurora destination still requires its own authenticated
provider contract and verified TLS.
