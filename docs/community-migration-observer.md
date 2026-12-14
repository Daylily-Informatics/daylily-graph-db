# Community PostgreSQL migration observer

Use this opt-in path on a private Compose network running PostgreSQL 16.13 when the database owner and the server's sole administrator are different logins. The owner keeps the database, objects, sequence locks and audit identity. The observer supplies the catalog visibility the owner lacks. The existing Aurora and ordinary PostgreSQL procedures remain separate.

| Connection | Login | Database | Responsibility |
| --- | --- | --- | --- |
| Target | Database owner | Application database | Inventory, migrations and allocator changes |
| Control | Same owner | Separate control database on the same server | Connection gate, journal coordination and access restoration |
| Observer | Existing sole superuser | Same control database | Read-only server identity, startup settings and activity |

The observer uses read-only transactions from its first identity query. It never opens the application database. The administrator still has privileges outside this connection. Keep its credentials in a separate private operator configuration, outside the runtime containers, logs and receipts. The Compose driver disables SSL. Use only an isolated, trusted network.

## Before maintenance

1. Prepare [the normal migration environment](operator-migrations.md), approved backup, sequence mappings and durable journal. Stop all clients of the target database for the maintenance window. Other databases may remain active.
2. Retain the original target owner configuration. Use a second absolute configuration for that same login on the separate control database. The owner must already have access to both databases.
3. In a third absolute TapDB config, set the target to that control database and its operator to the existing administrator. Both control configs must use the exact Compose endpoint and port. No login may be a member of the observer role, and the observer must have no role memberships.
4. Obtain the following identity fields from the trusted server administrator. Supply exactly these fields in a private JSON file with no password or secret. A file alone cannot authorize a fence. The observer must correlate the live owner connection, start time and server with this identity.

| Field | Type | Value |
| --- | --- | --- |
| `schema_version` | String | `tapdb-compose-observer/v1` |
| `system_identifier` | Decimal string | PostgreSQL system identifier |
| `server_version_num` | Integer | `160013` |
| `host`, `port` | String, integer | Exact private endpoint and server port |
| `database`, `database_oid` | String, integer | Application database and assigned OID |
| `control_database` | String | Separate maintenance database |
| `owner`, `owner_oid` | String, integer | Authenticated database owner and assigned OID |
| `observer`, `observer_oid` | String, integer | Sole existing administrator and assigned OID |

## Apply the reviewed preflight

Use absolute paths for all file variables. Keep the existing attribution, historical inventory and recovery-family options required by the operation. Review the preflight receipt before the second command. Use a new output file for each receipt.

```bash
tapdb --config "$TARGET_CONFIG" db schema migrate --dry-run \
  --sequence-mappings "$SEQUENCE_MAPPINGS" --receipts-dir "$JOURNAL" \
  --receipt "$PREFLIGHT"
```

```bash
tapdb --config "$TARGET_CONFIG" db schema migrate --apply \
  --sequence-mappings "$SEQUENCE_MAPPINGS" --receipts-dir "$JOURNAL" \
  --preflight-receipt "$PREFLIGHT" --receipt "$RESULT" \
  --establish-writer-fence --control-config "$CONTROL_CONFIG" \
  --provider-contract "$PROVIDER_CONTRACT" --observer-config "$OBSERVER_CONFIG"
```

The same observer inputs apply to `db sequences advance` with a native fence and `db sequences reconcile`. Leave them out for normal service operation. The fence refuses an extra privileged role, an unobservable owner, a competing target client or startup settings that the observer cannot establish. No monitoring role is granted to the owner.

## Recovery

If the observer disconnects or the gate stays closed, preserve the complete journal, including hidden files. Use the existing reconciliation procedure with the original receipt and exactly the same observer contract. A committed migration must not be replayed. Follow the release receipt and required runtime-principal binding before reconnecting services.
