# Native operator migrations for TapDB

**Keeping the same primary?** Start with the [in-place upgrade runbook](in-place-upgrades.md).
It separates one-time adoption from later upgrades and shows how to
recover a pending stage without repeating committed work.

For **TapDB 20** review [which service writers gain reference registration](tapdb-20-release-notes.md#who-can-create-an-object-reference)
before preparing a transfer or SQL update. The operator preserves historical
approvals. A previous explicit revocation stops migration for owner review.
The [consumer guide](semantic-adaptor-migration.md) covers the change from
19.1.1 and the separate steps for semantic readers.

For transfers and in-place SQL and issuer updates, use the
[native migration and recovery procedure](tapdb-19-release-notes.md).
If the active database already received a standalone registry revision,
review [how to recognize the applied change](tapdb-19-release-notes.md#recognize-a-registry-revision-already-applied-to-the-active-member)
before preparing an in-place update. The procedures below cover separate,
lower-level operations. For individual typed changes, start with
[typed migration eligibility](typed-migrations.md).
A compatible service can stop at M-1. M-2 handles one eligible metadata change.
For historical SQL and identity-sensitive changes, use the full procedure here.
The existing `db schema migrate` command keeps its original evidence contract.
Use [debug timing](debug-timing.md) to distinguish writer exclusion, transfer,
local evidence preparation, comparison and recording the outcome.

The standalone `db schema migrate` retains the issuer. Review the [configured EUID format](identity-and-scoping.md#review-an-euid-format-change)
before changing the writer. An M-1 schema decision conveys no permission
to switch issuance. A v1 to v2 transition needs separate, explicit consent.

For a private Compose server with a separate database owner and administrator,
use the [community migration observer](community-migration-observer.md) with
the native schema migration and sequence commands.

## Tuning migration evidence capture

On either `tapdb db schema migrate --dry-run` or `tapdb db schema migrate --apply`,
append any of these positive integer options to the normal operator command.
Supply them on each invocation you want to tune. The receipt format, required
evidence, recovery journal, writer fence and authorization stay the same.

| Option | CLI default | What changes |
| --- | ---: | --- |
| `--inventory-workers` | 1 | Inline at 1. Higher values use spawned processes for CPU preparation in cursor order. |
| `--inventory-rows-per-fetch` | 256 | Rows per ordinary cursor fetch, including full audit evidence. |
| `--inventory-audit-rows-per-fetch` | 64 | Rows per ordered audit digest fetch, only when that mode is already approved. |

For example, `--inventory-workers 4` keeps both fetch sizes unchanged.
To try the combined configuration on a disposable copy, append
`--inventory-workers 4 --inventory-rows-per-fetch 4096 --inventory-audit-rows-per-fetch 1024`.
Only the owner reads the database. The same worker pool serves each inventory
in a command, including committed recovery. Larger fetches increase buffered
data and workers add memory and interprocess transfer. Compare on the intended
operator host before choosing a setting. A larger fetch does not raise evidence
limits or enable a different audit policy.

Standard error reports elapsed seconds since command startup and seconds since
the previous progress message. Each completed table includes rows, UTF-8 source
bytes, wall time in seconds and rows per second. These are client observations,
including transfer and encoding. They exclude row contents and stay outside
the migration evidence. A commit message alone does not release the writer fence.
If recovery remains pending, keep the original journal and reconcile the
committed migration without replaying apply.

For the PostgreSQL 18.6 upgrade, see [the 16.0.0 migration guide](tapdb-16-release-notes.md).

TapDB pins `meridian-euid==2.1.0` for wire specification `2.0.0`.
Install the scoped historical readers before authorizing new issuance.
Use the explicit operator target and the reviewed migration receipts.
The migration `20261213_150000_versioned_meridian_issuance.sql` installs
the versioned allocator. Historical keys retain their original bytes, ownership,
allocation history, lineage and audit evidence. An existing profile stays
on its declared contract until a separately authorized transition.
Never choose a codec by counting separators. See [Upgrading to TapDB 15](upgrading-to-15.md).

## Complete operator environment

Operator images have their own release lifecycle. The TapDB source and PyPI
release do not publish an image. The recipe in `docker/operator.Dockerfile`
requires the exact numeric source tag as the `TAPDB_VERSION` build argument.
The operator publication records the pushed image and its digest.

- PostgreSQL 18.6 clients and their Debian Bookworm runtime dependencies come
  from one digest-pinned official PostgreSQL image.
- Digest-pinned uv 0.11.16 installs Python 3.12.12 and the frozen TapDB lock file.
- For a release, set `TAPDB_VERSION` to its exact published source tag.
  The lock file selects `meridian-euid==2.1.0`. The older 14.0.0 operator
  belongs to its historical release.
- The image records installed OS package versions in `/opt/operator-os-packages.txt`.
- It starts the TapDB CLI as UID 1000. It does not start a PostgreSQL server.

Build only on the designated EC2 host, from the final numeric release tag.
Do not assemble Ubuntu PostgreSQL binaries inside Debian containers. Select
this complete environment, or another explicitly supported complete operator
environment, before downtime. A PostgreSQL 15 dump client is not suitable for
the reviewed PostgreSQL 16 source; existing native client-version controls remain.

For container execution, mount the config, AWS config/credential paths, CA file,
attribution envelope, recovery journals and receipt directories at their exact
absolute paths. Keep credential files read-only and make native log/output
directories writable by the selected operator UID. Do not bake credentials into
the image. For IAM access on EC2, explicitly choose the network/credential access
configuration appropriate to the host; there is no automatic backend discovery.

## Prepare before stopping a service

Resolve these inputs before quiescence:

| Input | Requirement |
| --- | --- |
| TapDB config | Exact absolute path and physical database/schema identity |
| Execution backend | Explicit native executable or complete container invocation |
| PostgreSQL clients | Matching supported major and OS dependency closure |
| AWS access | Explicit profile and absolute AWS config path for that executor |
| Logs and receipts | Writable absolute paths; retain the original recovery journals |
| Attribution | Explicit v1 actor/service JSON; forward it to application child processes |
| Migration mode | `preserved` existing database or `fresh` replacement |
| Stop boundary | Explicit `runtime_bind`, `app_bootstrap`, or `activate` |

The runtime binding step follows schema/template work and precedes application
seeding. Restarting an application, switching an image, or activating a service
is a separately selected stage. A prepared run stopping at `app_bootstrap` does
not activate anything.

## Migration runner

Use [the TapDB 19 guide](tapdb-19-release-notes.md) for ordinary transfers
and internal updates. Complete any outstanding 18.x command attempts with the
original operator before adoption. The 19 operator does not accept command lists.

## Native progress and capture cost

Schema migration emits progress on stderr from the executing operation:
asset/history loading, each table's inventory capture, source comparison,
each SQL migration, preservation comparison, allocator advancement, commit,
native completion, fence release, and final receipt writing. These are events
inside existing stages, not periodic polling, new probes, or extra checks.

Preflight reuses the identity and sequence inventories it already captured in
the same snapshot when composing the source contract. It no longer scans the
full history again for that composition. This is not cross-transaction caching;
an old on-disk inventory is not substituted for current capture. Existing
preservation comparisons and post-commit controls remain intact.

Receipt files already use incremental JSON encoding. `db identity inventory
--receipt /absolute/operator/source.json --receipt-only` now avoids serializing
the entire inventory again to stdout. The complete evidence stays in the file.
Explicit compact audit mode remains available only for its reviewed migration
closures, including this exact function-only Meridian migration. No limits are
automatically raised and no measured speedup is claimed without an actual run.

## Archived and retained

After a successful native backup and source contract, `db archive fence --apply`
uses the existing native acquisition API to close the old database's connection
gate. It deliberately leaves the gate closed when its operator sessions end.
Use explicit `--source-contract`, `--control-config`, `--receipts-dir`, and new
`--receipt` paths; supply the existing provider/quarantine contracts where required.

`db archive retain` consumes the successful native fence, source contract,
backup result and original journals. It writes the `archived_retained` result
into the existing fence journal and a selected receipt file. It does not delete
the old database, read the backup again, reset counters, restore ACLs, or open
connections. It records the physical source identity, backup location, source
contract, recovery family, original fence and retained allocator floors.

```bash
tapdb --config /absolute/operator/source.yaml db archive retain \
  --fence /absolute/operator/source-fence.json \
  --source-contract /absolute/operator/source.json \
  --backup-result /absolute/operator/backup-result.json \
  --receipts-dir /absolute/operator/recovery-journal \
  --backup-receipts-dir /absolute/operator/backup-journal \
  --receipt /absolute/operator/archived-retained.json
```

To restore or reactivate an archived generation:

1. Keep its original receipt, backup, config identity, recovery family and all
   journal roots. Account for every later generation, including failed and
   ambiguous allocator reservations.
2. Quiesce each known physical generation through native writer-fence
   reconciliation, including the archived database. Retain each latest successful
   family-bound quarantine receipt. Application writes since an earlier backup
   must be represented by those current native allocator observations.
3. Run `db archive restore-plan` with `--archive`, a new `--receipt`, and repeated
   `--generation-quarantine` paths for every known generation. It unions their
   high-water observations and the original/family retained floors. Missing
   generation evidence fails; it never opens a gate.
4. Feed that plan's `floors` into the existing native reviewed recovery/sequence
   advance workflow, retaining its explicit recovery family and original journals.
   Use the owning backup/fence controls for restore and release. Bind runtime
   access before any separately authorized activation.

The registry and recovery family cannot detect undeclared writable database
copies. They coordinate declared allocation authority and recorded generations;
they do not introduce a global allocator service.
