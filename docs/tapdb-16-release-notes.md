# TapDB 16.0.0 migration and release notes

TapDB 16 changes the server requirement from PostgreSQL 16.13 to **PostgreSQL
18.6**. For Aurora, select RDS engine version `18.6` and use a writer reporting
`18.6.2`. Install with `python -m pip install "daylily-tapdb==16.0.0"` or
`python -m pip install "daylily-tapdb[aurora]==16.0.0"`. Installation leaves
existing databases untouched. Keep the old service on its compatible library
until the destination has been accepted.

[Meridian EUID 2.1.0](https://github.com/lsmc-bio/meridian-euid/releases/tag/2.1.0)
uses wire specification `2.0.0` and references
[Meridian Registry 0.3.2](https://github.com/lsmc-bio/meridian-registry/releases/tag/0.3.2).
Retain the selected registry snapshots, original identifiers, existing
assignments and explicit issuance profile. Installing the package grants no rights.

## Choose the operation

| Goal | Source state | Destination |
| --- | --- | --- |
| Inspect historical records in a second location | Original writer may remain active | New, isolated, operator-only database with read-only protections |
| Move a live service | Quiesced source, final writer fence and recovery evidence | Separate recovery with authorized issuance and principal binding |
| Start a new service | No imported history | Fresh schema and its own approved issuance policy |

```mermaid
flowchart LR
    A[Native full backup] --> B{Purpose}
    B -->|historical_copy| C[Check original namespace]
    C --> D[Read-only operator copy]
    B -->|fenced_source_recovery| E[Validate fence and recovery family]
    E --> F[Restore and reconcile allocation floors]
    F --> G[Bind principals and accept replacement]
```

## Inspect an archive in another location

Use a trusted native full backup with an intact source contract, allocator
inventory and the required recovery evidence. Configure the destination
operator against an existing control database. Preserve the client ID,
logical database name, schema, site, owner and original issuance profile.
The physical endpoint and database may change. Keep the runtime role separate.

Save `{"purpose":"historical_copy"}` as an absolute JSON file. If the source
contract contains a recovery family, also copy its exact `recovery_family`
object and retain the required journals. Set the shell variables below to
reviewed values. Both configuration paths must be absolute. The control
connection must use the destination endpoint and operator. The new database
name must be different from both configured databases.

```bash
tapdb --config "$DESTINATION_CONFIG" --json backup restore-plan \
  --backup-id "$BACKUP_ID" --target-database "$NEW_DATABASE" \
  --recovery-source "$COPY_EVIDENCE" --control-config "$CONTROL_CONFIG"
```

Review the target, steps and blocking checks. Supply the resulting
`plan_fingerprint` as `REVIEWED_FINGERPRINT`. If the provider requires a
contract, include the same `--provider-contract` file in both commands.

```bash
tapdb --config "$DESTINATION_CONFIG" --json backup restore \
  --backup-id "$BACKUP_ID" --target-database "$NEW_DATABASE" \
  --recovery-source "$COPY_EVIDENCE" --control-config "$CONTROL_CONFIG" \
  --plan-fingerprint "$REVIEWED_FINGERPRINT"
```

Check the restore result for `ok=true`, `historical_copy=true` and
`principal_binding_required=false`. Retain the receipt. The destination
defaults to read-only transactions, blocks writes to restored tables and
withholds application access. Only the trusted operator should inspect it.
The database owner can change database protections, so keep privileged
credentials restricted. Never bind a service to this copy or promote it.
Failed recovery stays subject to the [quarantine procedure](backup-and-recovery.md).

## Move the writer

Start a separate [fenced recovery](service-readiness.md) from the authorized
source. For a move across servers, use the destination for `--config`,
`--control-config` and any destination `--provider-contract`. Pass both
`--source-config` and `--source-control-config` to stage and apply. Use
`--source-provider-contract` for the original Aurora provider evidence when
required. Each control connection must reach its own server. Supply the
same evidence and reviewed fingerprint at apply. Credentials stay in the
separate operator configurations.

Take the final native backup under the original contract, retain
the exact recovery family and independent journals, and supply the verified
source fence and final inventories. The destination must be eligible to
issue under the approved policy. Resolve all recovery floors before binding
its runtime principal. Keep the source fenced through cutover. If the
destination has issued identifiers, reconcile its new allocations before
considering any rollback. Never reopen an old writer from a stale dump.

The 16.13 to 18.6 comparison accounts for PostgreSQL 18's catalog entries
for enforced column nullability and for differences in database sort order.
It still rejects missing constraints. See the
[operator procedure](operator-migrations.md), [backup controls](backup-and-recovery.md)
and [service acceptance steps](service-readiness.md) before enabling traffic.
