# Outbox and recovery operations

Use a **dedicated disposable TapDB database**, its own storage and receipt journal, and a separate destination for each isolated restore. These measurements persist records. Keep production data, real subscribers, background dispatchers and other writers off this target. The outbox transport runs in Python and makes no network delivery. An unrelated dispatcher could still pick up a committed benchmark event.

Use the [setup instructions](README.md) for the selected TapDB version. The commands below assume the same Python environment as TapDB, an explicit v4 config with a tenant and runtime access, and the seeded `message/webhook/event/1.0` template. Recovery also needs the configured operator, local backup storage, journal and matching PostgreSQL client tools. A backup measures the **whole configured schema**. For a repeatable comparison, run CAP-6 on a known populated dataset before adding the outbox records or use a separate target for each study.

## Choose the run

Replace the example paths, public label and revision with your own values. Keep the label free of database, tenant and operator names. Use a new private state directory per target. Keep config, credentials, operator files, native responses and private state outside the aggregate output directory.

```sh
run_tapdb_auxiliary() {
  python -m tapdb_benchmark \
    --config /srv/tapdb-study/private/tapdb-config.yaml \
    --environment /srv/tapdb-study/environment.json \
    --state /srv/tapdb-study/private/state \
    --out /srv/tapdb-study/results \
    --label local-study --revision "${REVISION:?Set REVISION to the installed TapDB version or commit}" --pool 8 "$@"
}
```

Each invocation returns its own status and writes an aggregate result once the runtime is initialized. Stop on a nonzero status. Use the `result` fields to distinguish incomplete work from an operational failure. CLI argument and setup errors can occur before a report is written.

## W-9 local fanout

```sh
run_tapdb_auxiliary outbox --workers 1 4 --fanouts 1 2 8 \
  --messages 10 --batch-size 20 --payload-bytes 1024
```

The defaults run the six combinations above. Each cell creates ten canonical messages, committing each message and its fanout together. The payload size counts ASCII bytes in the text field. The full sweep creates 60 messages and requests 220 destination rows. Every repeat adds new rows. There is no automatic deletion or queue drain.

Only event IDs returned by that cell's `enqueue_fanout` calls enter its native claim query. The session retains the configured role, issuer, tenant and domain. The added ID predicate keeps other events out of the worker and contributes to query cost, particularly for large cells. The local callback returns a typed processed receipt using the message's persisted machine UUID. No webhook, network latency or downstream application work is measured.

| Field | Reading |
| --- | --- |
| `production_s` | Wall time for producing and committing the messages and destination rows |
| `dispatch_s` | Time from the end of production through the last worker return, including worker setup |
| `produced`, `claimed`, `callbacks` | Destination rows inserted, native claims returned and callback invocations |
| `attempts`, `failed_attempts`, `retries` | Committed native attempts, attempts without a processed receipt and actual retry schedules |
| `processed_destinations`, `processed_per_s` | Distinct event rows with a committed processed receipt, and that count divided by dispatch seconds |
| `max_age_s` | Longest observed duration between event creation and callback entry, including time in the production queue |

Status 1 means a cell failed to process every requested destination or recorded a failed attempt. The sweep stops there. Status 2 means an operation raised an exception. Completed cells remain in the report. A failure can leave committed messages or pending deliveries in the disposable database.

## CAP-5 optional lease turnover

```sh
run_tapdb_auxiliary turnover
```

This deliberately occupies one callback for an entire **native lease**, normally 300 seconds on the study revision. The first worker commits its claim and waits outside the transaction. A second worker polls once before expiry and once at the recorded expiry. It returns a processed receipt on reclaim. The original callback then reports a local transport failure. The driver does not shorten the lease, edit timestamps, force a retry or query the queue again.

An observed turnover has one initial claim, zero early claims, one reclaim, one processed destination, one first-attempt failure without a retry and zero scheduled retries. `failed_attempts` therefore includes one deliberate failure on success. The counters come from native claim results and committed attempts. They do not inspect the final row independently. A clock offset between client and PostgreSQL can affect the expiry poll. A missed turnover is reported as status 1 and an operational exception as status 2.

## CAP-6 backup and isolated recovery

Each command runs one native `python -m daylily_tapdb.cli` operation in the current interpreter. Use an explicit operator attribution file for each phase. Supply the authenticated actor's `actor_kind` (`human` or `service`), `actor_issuer`, `actor_subject`, `service_identity`, `request_id` and `operation_id` in a version 1 JSON object. Keep the original source configuration for all three phases. Use its approved recovery evidence. A standalone rehearsal without a recovery family uses the following JSON file.

```json
{"purpose":"isolated_rehearsal"}
```

If a recovery family is already part of the archive contract, preserve its unchanged `recovery_family` in the evidence. Only isolated rehearsal is supported. The destination must have a distinct, explicit database name on the configured server. Use an unused name dedicated to this study. TapDB applies its own source identity, schema, storage, fencing and target rules.

### 1. Create a full archive

```sh
run_tapdb_auxiliary backup create --trial 1 \
  --attribution /srv/tapdb-study/private/create-actor.json
```

Creation reports row and sequence counts, snapshot use, dump bytes and identity inventory bytes. A refused creation cannot be used as a restore point. When the native inventory budget is reached the aggregate includes `limit_name`, `configured_value`, `attempted_value`, `processed_rows` and byte counts where available. Preserve the refusal as the observed boundary.

### 2. Stage and inspect the isolated plan

```sh
run_tapdb_auxiliary backup restore-plan --trial 1 --plan 1 \
  --target-database tapdb_study_rehearsal_1 \
  --recovery-source /srv/tapdb-study/private/recovery.json \
  --attribution /srv/tapdb-study/private/plan-actor.json
```

The plan uses the backup ID from the successful create response. Review the native plan, destination, required actions and warnings privately. In this example the full plan is `/srv/tapdb-study/private/state/backup-1/plan-1/result.json`. Planning leaves the target unchanged.

### 3. Apply only the approved plan

```sh
run_tapdb_auxiliary backup restore --trial 1 --plan 1 \
  --target-database tapdb_study_rehearsal_1 \
  --recovery-source /srv/tapdb-study/private/recovery.json \
  --attribution /srv/tapdb-study/private/restore-actor.json
```

This command creates or imports into the designated isolated destination. It uses the staged backup ID and plan fingerprint, passes the specified target and recovery file, and lets TapDB enforce the reviewed plan. There is no in-place mode, manual database lifecycle, override, post-restore binding or cleanup command. Keep every retained or quarantined target under native recovery control. A successful isolated restore can still require separate principal binding and service acceptance.

### Results and interrupted work

Trial and plan numbers are positive integers and default to 1. Use a new trial for each archive. A new plan number lets you stage another isolated rehearsal from the same successful archive. Existing operation directories are retained. The example uses the following private locations.

| Operation | Private directory |
| --- | --- |
| Creation | `/srv/tapdb-study/private/state/backup-1` |
| Plan | `/srv/tapdb-study/private/state/backup-1/plan-1` |
| Restore | `/srv/tapdb-study/private/state/backup-1/plan-1/restore` |

Each directory contains private `stderr.log` and the native response in `result.json` on success or `failure.out` on refusal. These can contain sensitive operator material. Share only aggregate output. Native exit 1 indicates a finding and 2 an operational failure. `native_exit_code` records the child status separately from benchmark failures, including signal termination. If a native operation succeeded but report writing failed, preserve the native outcome. Resolve interrupted operations through TapDB's receipts and recovery procedure before deciding whether a new operation is appropriate.

`elapsed_s` measures the CLI process. On Linux and macOS, `children_peak_rss_bytes` is the operating system's high-water mark for completed children of this benchmark process. Use a fresh invocation for each phase. This metric excludes the PostgreSQL server's working set and is not a sum across concurrent processes. Aggregate checks count the native statuses. `retained_floors`, `quarantined` and `rebind_required` describe the restore outcome where available.


### Reading response timings

Kit 2.2.0 records the JSON serialization performed by the driver in W-2, W-3
and W-4 as `serialization_ms` alongside response size in bytes. The growth
report includes the median and p95 where available. The value is part of
service time. It excludes the earlier graph revision serialization and
hash, visible in the separate TapDB `graph.revision` trace. Compare paired
samples within a run. Subtracting two p95 values does not isolate a phase.
