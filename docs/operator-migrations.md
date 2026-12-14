# Native operator migrations for TapDB 17

For in-place work, start with [typed migration eligibility](typed-migrations.md).
A compatible service can stop at M-1. M-2 handles one eligible metadata change.
For historical SQL and identity-sensitive changes, use the full procedure here.
The existing `db schema migrate` command keeps its original evidence contract.
Use [debug timing](debug-timing.md) to distinguish writer exclusion, transfer,
local evidence preparation, comparison and recording the outcome.

A schema upgrade retains the issuer. Review the [configured EUID format](identity-and-scoping.md#review-an-euid-format-change)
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

## Receipt-driven stage runner

`tapdb db migration-run` composes existing commands; it does not replace their
fences, receipts, destructive-action confirmations, or failure handling.

```mermaid
flowchart LR
  P[Explicit preparation] --> Q[Quiesce]
  Q --> B[Native backup]
  B --> M{Selected mode}
  M -->|preserved| S[Native schema migration]
  M -->|fresh| A[Archive old database]
  A --> C[Create target and schema]
  C --> F[Advance retained floors]
  F --> T[Templates]
  T --> R[Runtime binding]
  S --> R
  R --> H[Selected stop boundary]
  H -->|explicitly selected| I[Application bootstrap]
  I --> J[Selected stop boundary]
  J -->|explicitly selected| V[Tagged activation]
```

A definition is a JSON object with exactly these fields:

- `run_id`: operator-chosen lowercase letters, digits and underscores.
- `mode`: `preserved` or `fresh`.
- `stop_after`: `runtime_bind`, `app_bootstrap`, or `activate`.
- `execution_backend`: explicit descriptive backend name.
- `operator_argv`: complete argument array ending at the native TapDB executable
  or container entrypoint. Its first executable path is absolute. The runner
  appends `--config`, `--attribution`, and each native command's arguments.
- `working_directory`, `log_directory`, `aws_config_file`, `attribution`:
  explicit absolute paths. `aws_profile` is the explicit profile name.
- `stages`: an ordered list of objects with `kind` and `commands`.

Native commands contain `config` (an absolute path) and `argv` (a string array
starting at the native subcommand, for example `db`, `schema`, `migrate`).
External commands contain only `argv`, beginning with an absolute executable.
Shell command strings are not accepted. Application bootstrap arguments must
explicitly forward `--attribution` and its envelope path. Include the application's
own backend selector where required. The runner never guesses it.

Stage order is `quiesce`, optional `source_capture`, `backup`, then the selected
mode's stages, followed by `runtime_bind`, optional `app_bootstrap`, and optional
`activate`. Fresh replacement requires `archive`, `create_target`, `schema_apply`,
`allocator_advance`, and `templates`. Preserved migration requires `schema_migrate`
and can include an explicitly needed `schema_apply` or `templates` stage.

Each stage can contain native plan/apply command pairs with exact evidence
paths. `schema_migrate`, `allocator_advance`, and `runtime_bind` must end with
their owning `--apply` command. The archive stage can first run `db archive fence
--apply` and then `db archive retain`. Native confirmation requirements are not
answered by the runner. Never add blanket confirmation flags to a definition.

```bash
tapdb --config /absolute/operator/target.yaml db migration-run prepare \
  --definition /absolute/operator/migration-definition.json \
  --receipt /absolute/operator/prepared-run.json

tapdb --config /absolute/operator/target.yaml db migration-run resume \
  --plan /absolute/operator/prepared-run.json \
  --receipts-dir /absolute/operator/run-journal
```

Preparation resolves existing native config requirements, the attribution
envelope, paths and selected lifecycle before service shutdown. Native command
results remain the authority: exit zero records completion and no second probe
is added. stdout/stderr are retained per command and attempt; native stderr
progress is also relayed to the operator.
The successful stdout is also retained at `RUN_ID_COMMAND_INDEX.stdout` in the
selected log directory, with a three-digit zero-padded command index. Later
stages can consume that stable path after a retried command succeeds.

Resume skips completed commands. A successful allocator advance is never
repeated merely because application seeding failed later. Native nonzero exits
stop the run and propagate failure. Resume retries the unfinished command under
its original native controls. If those controls require reconciliation or a
changed reviewed plan, complete that owning operation first; the runner does
not invent new receipt paths or bypass a fence.

An interrupted launch with no recorded outcome is ambiguous and is not retried.
Use the owning command's reconciliation procedure, then `migration-run reconcile`
with an explicit JSON result containing `plan_sha256`, `command_index`,
`disposition` (`succeeded` or `retryable`) and the absolute `native_receipt` path.
This records the operator's disposition against retained native evidence; it
does not itself reconcile a database, erase allocator reservations, or release
a writer fence. A different target, command definition or TapDB version needs
a new reviewed plan, not edits to an existing run.
Successful reconciliation consumes the owning result: committed allocator or
migration evidence, applied runtime binding, native archive/fence outcome or
successful backup result. Other commands require a retained exit result with
`returncode: 0`. A retryable disposition never marks a stage complete.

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
