# Relocate a quarantined PostgreSQL 16 source to Aurora 18.6

TapDB 18.0.7 accepts one final full backup and a live read-only proof of the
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

## Retain records issued by TapDB

A single source database can contain both application records and global
records that TapDB issued when installing its templates. During a fenced
relocation, the restore planner uses the archived inventory of that database
to resolve the original issuer. A prefix identifies a role in this inventory.
It gives the target application no right to issue new IDs for that role.

| Historical row | Evidence required for the core issuer |
| --- | --- |
| Template (`TPX`) | Global native template matching the packaged definition or an exact archived system user, webhook or external reference definition |
| Governance instance (`GVR`) | Original global template, matching discriminator and matching validator, terminology, relationship or position definition |
| System user referenced by an audit (`SYS`) | Global `actor_instance` linked to the packaged `actor/user/system/1.0` template. This lookup confers no login, role or allocation rights. |
| Audit entry (`ADT`) | Original native table, primary key and EUID of one of those records in the same domain, with the same global scope |

The manifest sample may omit both the subject of an audit and its template.
The operator follows the original keys in the archived instance and template
tables. The registry must assign each prefix to TapDB, and the original
issuer, scope and template definition must match. Resolving this reference
leaves the manifest sample and application prefix claims unchanged.

For application-issued external references (`XRF`), the September 2026
definition of `reference/external_identifier/tapdb_object/1.0` shares its
coordinates with an older TapDB definition. Commit `7eccfe1` changed the
application definition's version to `2.0`. Restore follows the original
template key and requires the application's registered template prefix,
global template, original definition and matching instance type. It keeps
the recorded version and grants no issuance rights. An application cannot
substitute the earlier TapDB-owned definition.

Application-issued lineage (`EDG`) still requires the application issuer.
The planner evaluates the shared roles together, so an unresolved record can
block the entire group. Inspect the named prefix and table in the finding.
Keep the original issuer, audit evidence, source contract and archive intact.
After a rejected plan, prepare a new plan against that archive and use its
own reviewed fingerprint. No import has begun at this stage.

## Continue an import interrupted by a missing audit role

During a PostgreSQL 16 relocation, TapDB defers runtime audit reads to
native principal binding. Historical roles can remain absent. Existing
roles still receive mutation denials. The result lists missing roles under
`audit.deferred_runtime_grants`. Never create placeholder principals to
finish a restore.

Use this continuation only when the destination committed its sequence
advance, then the audit transaction rolled back on an undefined role in
`pg_catalog.pg_has_role`. Both the ambiguous recovery record and the failed
`backup_restore` record must show this error. Preserve the imported database,
original source quarantine and recovery family. Keep all source and sibling
journals unchanged. Only the destination journal advances during recovery.

```mermaid
flowchart LR
    A[Committed allocator] --> B[Audit transaction rolled back]
    B --> C[Review destination takeover]
    C --> D[Quarantine destination]
    D --> E[Review continuation plan]
    E --> F[Close gate and finish audit]
    F --> G[Verify and release destination]
    G --> H[Bind runtime principals]
```

1. Set the variables below to absolute paths from the failed operation.
   Use the destination operator at its registered configuration path with
   the imported database selected. Keep the original separate control
   database. Use the receipt ID from the destination `acquire_intent` as
   `FENCE_INTENT_ID` and choose new receipt paths. Prepare the review.

   ```bash
   takeover=(
     --control-config "$DEST_CONTROL"
     --receipts-dir "$DEST_JOURNAL"
     --fence-intent-receipt-id "$FENCE_INTENT_ID"
     --provider-contract "$DEST_PROVIDER"
     --sequence-mappings "$SEQUENCE_MAPPINGS"
     --recovery-family "$FAMILY"
   )
   tapdb --config "$DEST_OPERATOR" --json db sequences reconcile \
     "${takeover[@]}" --receipt "$TAKEOVER_PLAN"
   ```

2. Review the target, original permissions, physical database and retained
   allocations. Apply the unchanged takeover only after approval.

   ```bash
   tapdb --config "$DEST_OPERATOR" --json db sequences reconcile \
     "${takeover[@]}" --apply --preflight-receipt "$TAKEOVER_PLAN" \
     --receipt "$DEST_QUARANTINE"
   ```

3. The destination operator now has exclusive application access. Return
   the destination operator configuration to its original maintenance
   database for restore staging. Set `FAILED_RESTORE_ID` to the failed
   `backup_restore` receipt ID. Keep the **source** quarantine receipt on
   `--quarantine-receipt`. Append these two options to the original
   `tapdb backup restore-plan` invocation, retaining all source proof,
   mapping, backup and destination arguments.

   ```text
   --resume-restore-receipt-id "$FAILED_RESTORE_ID"
   --destination-quarantine-receipt "$DEST_QUARANTINE"
   ```

4. Review the new continuation steps and fingerprint. Apply the original
   `tapdb backup restore` with both new options and the **new**
   `--plan-fingerprint`. TapDB closes the destination gate and uses the
   recorded allocator commit. It skips database creation, archive import
   and sequence advancement. Reservations for future attempts remain in
   the journal. The ordinary post-restore checks and release
   run on the retained connection. Success leaves runtime binding pending.

An unrelated failure, stale takeover, changed allocator, different source
or completed continuation cannot authorize another attempt. Keep the
database fenced and use the native recovery process for any new failure.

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

## Zebra simulation owner change

Only the isolated Zebra simulator may move from `simulation_owner` to
`dayhoff` with `--map-simulation-operator simulation_owner:dayhoff`.
The source database and its `postgres` control database stay on the
original local PostgreSQL 16.16 server. Keep the worker stopped, the
source quarantined and the existing recovery family and archive intact.

| Binding | Required value |
| --- | --- |
| Application and repository | `zebra-day` |
| Logical database | `zebra-day-simulation` |
| Physical database and schema | `tapdb_simulation` and `zebra_simulation` |
| Domain and runtime login | `Z` and `simulation_runtime` |
| New Aurora writer | `dayhoff-day-tapdb18` in `us-west-2` |

1. Keep the original source, control, quarantine and destination inputs.
   Add the following options to both `tapdb backup restore-plan` and
   `tapdb backup restore`. Set `PROOF_DIR` to the operator-owned absolute
   directory described under [Private transport](#private-transport-for-an-isolated-local-source).

   ```text
   --mode isolated --target-database tapdb_simulation
   --source-local-socket-dir "$PROOF_DIR"
   --map-simulation-operator simulation_owner:dayhoff
   ```

2. Review the proposed new database, both operator names and policy count
   before applying the plan. The fingerprint includes the mapping and proof
   directory. Use the same inputs and the reviewed fingerprint on apply.
   The Eckman option, a source provider contract or an observer is ineligible
   for this move.
3. Run the private relay during restore. The operator imports the original
   archive and recreates only the evidenced `tapdb_operator_access` policies
   for `dayhoff` in one transaction. A failed renderer or policy statement
   leaves the import uncommitted. Keep the target and recovery journal for
   native recovery.

The recovery evidence records `simulation_owner_transition` with both owners,
the original identity receipt and the affected policy tables. Ownership
comparison projects only the table owner and the operator grantee where the
audit format records it. The runtime login, tenant access, issuance rules,
row data and sequence protections remain unchanged. Do not create a placeholder
`simulation_owner` role on the destination. The web database and its `M`
issuer remain separate.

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
