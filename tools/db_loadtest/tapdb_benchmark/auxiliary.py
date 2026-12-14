"""Local outbox and isolated backup measurements for a disposable TapDB study."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock
from time import perf_counter, sleep
from uuid import uuid4

from sqlalchemy import event
from sqlalchemy.orm import sessionmaker, with_loader_criteria

from daylily_tapdb.models.outbox import outbox_event, outbox_event_attempt
from daylily_tapdb.outbox.contracts import DeliveryResult
from daylily_tapdb.outbox.repository import enqueue_fanout
from daylily_tapdb.outbox.worker import dispatch_batch


def _positive(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("Expected a positive integer")
    return number


def _absolute(value):
    path = Path(value)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError("Expected an absolute file path")
    return path


def add_commands(subparsers):
    outbox = subparsers.add_parser(
        "outbox", help="W-9 local fanout on a dedicated study database"
    )
    outbox.add_argument("--workers", type=_positive, nargs="+", default=[1, 4])
    outbox.add_argument("--fanouts", type=_positive, nargs="+", default=[1, 2, 8])
    outbox.add_argument("--messages", type=_positive, default=10)
    outbox.add_argument("--batch-size", type=_positive, default=20)
    outbox.add_argument("--payload-bytes", type=_positive, default=1024)
    outbox.set_defaults(func=run_outbox)

    turnover = subparsers.add_parser(
        "turnover", help="CAP-5 hold one local callback through the native lease"
    )
    turnover.set_defaults(func=run_turnover)

    backup = subparsers.add_parser(
        "backup", help="CAP-6 native backup or isolated rehearsal"
    )
    phases = backup.add_subparsers(dest="phase", required=True)
    for phase in ("create", "restore-plan", "restore"):
        parser = phases.add_parser(phase)
        parser.add_argument("--attribution", type=_absolute, required=True)
        parser.add_argument(
            "--trial", type=_positive, default=1, help="Private backup number"
        )
        if phase != "create":
            parser.add_argument(
                "--plan", type=_positive, default=1, help="Plan number in this trial"
            )
            parser.add_argument(
                "--target-database",
                required=True,
                help="Distinct disposable destination",
            )
            parser.add_argument("--recovery-source", type=_absolute, required=True)
        parser.set_defaults(func=run_backup)


def _produce(rt, conn, messages, fanout, payload_bytes):
    factory = rt.factory()
    owned = []
    body = "x" * payload_bytes
    for _ in range(messages):
        with rt.actor("produce"), conn.session_scope(commit=True) as session:
            message = factory.create_instance(
                session,
                "message/webhook/event/1.0",
                "Local benchmark message",
                tenant_id=rt.tenant,
                properties={"event_type": "capacity", "payload": {"text": body}},
            )
            inserted = enqueue_fanout(
                session,
                message.uid,
                [(f"local_{i}", str(uuid4())) for i in range(fanout)],
            )
        owned.extend(inserted)
    return owned


class _Dispatch:
    """Scope the native worker's claim SELECT to this cell's returned event IDs."""

    def __init__(self, rt, conn, owned):
        self.rt = rt
        self.conn = conn
        self.sessions = sessionmaker(bind=conn.engine)
        self.lock = Lock()
        self.counts = Counter()
        self.completed = set()
        self.max_age = None
        # The native claim API filters domain and owner, but not destination.
        # Only this maker receives the additional predicate, before SKIP LOCKED.
        scope = with_loader_criteria(
            outbox_event, outbox_event.id.in_(owned), propagate_to_loaders=False
        )

        @event.listens_for(self.sessions, "do_orm_execute")
        def restrict_claim(state):
            if state.is_select and not state.is_relationship_load:
                state.statement = state.statement.options(scope)

        @event.listens_for(self.sessions, "after_begin")
        def install(session, transaction, connection):
            if not transaction.nested:
                conn.install_transaction_context(connection)

        @event.listens_for(self.sessions, "after_flush")
        def observe(session, context):
            for attempt in session.new:
                if isinstance(attempt, outbox_event_attempt):
                    session.info.setdefault("study_attempts", []).append(
                        (
                            attempt.outbox_event_id,
                            attempt.attempt_no,
                            attempt.receipt_status == "processed",
                            attempt.retry_scheduled_dt is not None,
                        )
                    )

        @event.listens_for(self.sessions, "after_commit")
        def commit(session):
            with self.lock:
                for key, number, processed, retry in session.info.pop(
                    "study_attempts", ()
                ):
                    self.counts["attempts"] += 1
                    self.counts["retries"] += int(retry)
                    if processed:
                        self.completed.add(key)
                    else:
                        self.counts["failed_attempts"] += 1
                        if number == 1 and not retry:
                            self.counts["first_failures_without_retry"] += 1

    def measure(self, ev):
        age = (datetime.now(UTC) - ev.created_dt).total_seconds()
        with self.lock:
            self.counts["callbacks"] += 1
            self.max_age = age if self.max_age is None else max(self.max_age, age)

    def local(self, ev):
        self.measure(ev)
        return DeliveryResult.processed(ev.message.machine_uuid)

    def poll(self, batch, callback=None):
        with self.rt.actor("dispatch"):
            return dispatch_batch(
                self.sessions,
                callback or self.local,
                batch_size=batch,
                domain_code=self.conn.domain_code,
                issuer_app_code=self.conn.owner_repo_name,
            )

    def summary(self):
        return {
            "callbacks": self.counts["callbacks"],
            "attempts": self.counts["attempts"],
            "failed_attempts": self.counts["failed_attempts"],
            "retries": self.counts["retries"],
            "processed_destinations": len(self.completed),
            "max_age_s": self.max_age,
        }


def _fanout_cell(rt, conn, args, workers, fanout):
    start = perf_counter()
    owned = _produce(rt, conn, args.messages, fanout, args.payload_bytes)
    ready = perf_counter()
    dispatch = _Dispatch(rt, conn, owned)
    claimed = 0
    with ThreadPoolExecutor(max_workers=workers) as executor:
        while claimed < len(owned):
            count = sum(executor.map(dispatch.poll, [args.batch_size] * workers))
            claimed += count
            if not count or dispatch.counts["failed_attempts"]:
                break
    elapsed = perf_counter() - ready
    summary = dispatch.summary()
    expected = args.messages * fanout
    return {
        "workers": workers,
        "fanout": fanout,
        "messages": args.messages,
        "batch_size": args.batch_size,
        "payload_bytes": args.payload_bytes,
        "produced": len(owned),
        "claimed": claimed,
        **summary,
        "production_s": ready - start,
        "dispatch_s": elapsed,
        "processed_per_s": len(dispatch.completed) / elapsed if elapsed else None,
        "exit_code": int(
            len(dispatch.completed) != expected or bool(summary["failed_attempts"])
        ),
    }


def run_outbox(rt, args):
    cells = []
    result = {"workload": "W-9", "cells": cells, "exit_code": 0}
    try:
        with rt.connect(args.pool) as conn:
            for workers in args.workers:
                for fanout in args.fanouts:
                    cell = _fanout_cell(rt, conn, args, workers, fanout)
                    cells.append(cell)
                    if cell["exit_code"]:
                        result.update(exit_code=1, error="incomplete_dispatch")
                        return result
    except Exception as exc:
        result.update(exit_code=2, error=type(exc).__name__)
    return result


def run_turnover(rt, args):
    """Hold callback one, let a second worker reclaim, then return failure one."""
    result = {"workload": "CAP-5", "exit_code": 0}
    try:
        with rt.connect(args.pool) as conn:
            owned = _produce(rt, conn, 1, 1, 1024)
            dispatch = _Dispatch(rt, conn, owned)
            held = Future()
            release = Event()

            def late(ev):
                dispatch.measure(ev)
                held.set_result((ev.claimed_dt, ev.lease_expires_dt))
                release.wait()
                return DeliveryResult.transport_failed(
                    "Local callback completed after lease turnover"
                )

            start = perf_counter()
            with ThreadPoolExecutor(max_workers=1) as executor:
                first = executor.submit(dispatch.poll, 1, late)
                try:
                    # A failed claim or empty poll also wakes the coordinator.
                    wait((first, held), return_when=FIRST_COMPLETED)
                    if held.done():
                        claimed_at, expiry = held.result()
                        result["lease_s"] = (expiry - claimed_at).total_seconds()
                        result["early_claims"] = dispatch.poll(1)
                        sleep(max(0, (expiry - datetime.now(UTC)).total_seconds()))
                        result["reclaimed"] = dispatch.poll(1)
                finally:
                    release.set()
                result["initial_claims"] = first.result()
            result.update(dispatch.summary(), elapsed_s=perf_counter() - start)
            result["first_failures_without_retry"] = dispatch.counts[
                "first_failures_without_retry"
            ]
            if not (
                result["initial_claims"] == 1
                and result.get("early_claims") == 0
                and result.get("reclaimed") == 1
                and result["processed_destinations"] == 1
                and result["first_failures_without_retry"] == 1
                and result["retries"] == 0
            ):
                result.update(exit_code=1, error="turnover_not_observed")
    except Exception as exc:
        result.update(exit_code=2, error=type(exc).__name__)
    return result


def _backup_request(rt, args):
    """Use a successful private native response as the next command's input."""
    trial = rt.state / f"backup-{args.trial}"
    if args.phase == "create":
        return trial, ["create", "--class", "full", "--note", "TapDB capacity study"]

    target = args.target_database
    if not target.strip() or target.strip() == rt.database:
        raise _UsageError("distinct_isolated_database_required")
    recovery = json.loads(args.recovery_source.read_bytes())
    if recovery.get("purpose") != "isolated_rehearsal":
        raise _UsageError("isolated_rehearsal_required")

    plan = trial / f"plan-{args.plan}"
    source = trial if args.phase == "restore-plan" else plan
    previous = json.loads((source / "result.json").read_bytes())
    command = [
        args.phase,
        "--mode",
        "isolated",
        "--target-database",
        target,
        "--backup-id",
        previous["backup_id"],
        "--recovery-source",
        str(args.recovery_source),
    ]
    if args.phase == "restore":
        # The operator selects the reviewed plan. TapDB owns fingerprint
        # comparison and target, recovery-family and quarantine decisions.
        command.extend(["--plan-fingerprint", previous["plan_fingerprint"]])
        return plan / "restore", command
    return plan, command


class _UsageError(ValueError):
    """Only fixed, public diagnostic codes may be included in the report."""


def _failure_metrics(payload):
    error = payload.get("error") or {}
    message = error.get("message", "") if isinstance(error, dict) else ""
    marker = "Identity inventory limit exceeded: "
    if marker in message:
        metrics = {"error": "inventory_limit"}
        try:
            data, _ = json.JSONDecoder().raw_decode(message.partition(marker)[2])
        except json.JSONDecodeError:
            return metrics
        if data.get("limit_name") in (
            "max_rows",
            "max_row_bytes",
            "max_receipt_bytes",
            "max_audit_source_bytes",
        ):
            metrics["limit_name"] = data["limit_name"]
        for key in (
            "processed_rows",
            "accumulated_bytes",
            "attempted_bytes",
            "configured_value",
            "attempted_value",
        ):
            if type(data.get(key)) is int:
                metrics[key] = data[key]
        return metrics
    if "Live schema differs" in message:
        return {"error": "schema_inventory_mismatch"}
    if "autovacuum worker" in message:
        return {"error": "autovacuum_in_session_census"}
    return {"error": "native_backup_failure"}


def _backup_metrics(phase, payload):
    """Project fixed aggregate fields only. Native responses remain private."""
    if phase == "create":
        manifest = payload.get("manifest")
        if not manifest:
            return {}
        counts = manifest["row_counts"]
        sizes = {asset["name"]: asset["bytes"] for asset in manifest["included_assets"]}
        return {
            "counted_rows": sum(counts.values()),
            "instances": counts.get("generic_instance"),
            "lineage": counts.get("generic_instance_lineage"),
            "audit_rows": counts.get("audit_log"),
            "snapshot": manifest["consistency"]["mode"] == "snapshot",
            "archive_bytes": sizes.get("tapdb.dump"),
            "inventory_bytes": sizes.get("identity-inventory.json"),
            "sequences": len(manifest["sequences"]),
        }
    statuses = Counter(item["status"] for item in payload.get("checks", []))
    metrics = {
        f"checks_{key}": statuses[key] for key in ("pass", "fail", "warn", "skip")
    }
    if phase == "restore" and "quarantined" in payload:
        metrics["quarantined"] = bool(payload["quarantined"])
        metrics["rebind_required"] = bool(payload["principal_binding_required"])
        advanced = payload.get("sequences_advanced") or {}
        if "floors" in advanced:
            metrics["retained_floors"] = len(advanced["floors"])
    return metrics


def run_backup(rt, args):
    """Run exactly one native CLI operation, with no retries or cleanup."""
    result = {"workload": "CAP-6", "phase": args.phase, "exit_code": 0}
    try:
        directory, command = _backup_request(rt, args)
        # One private directory per operation preserves ambiguous outcomes
        # and prevents replacing the plan someone else has reviewed.
        directory.mkdir(mode=0o700)
        with (directory / "stderr.log").open("xb") as errors:
            started = perf_counter()
            child = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "daylily_tapdb.cli",
                    "--config",
                    str(rt.config),
                    "--attribution",
                    str(args.attribution),
                    "--json",
                    "backup",
                    *command,
                ],
                stdout=subprocess.PIPE,
                stderr=errors,
                check=False,
            )
            result["elapsed_s"] = perf_counter() - started
        code = child.returncode
        result.update(
            native_exit_code=code, exit_code=code if code >= 0 else 128 - code
        )
        # A refused (or quarantined) phase is never input to a later phase.
        output = "failure.out" if code else "result.json"
        (directory / output).write_bytes(child.stdout)
        if sys.platform in ("darwin", "linux"):
            import resource

            rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
            result["children_peak_rss_bytes"] = rss * (
                1 if sys.platform == "darwin" else 1024
            )
        try:
            payload = json.loads(child.stdout)
        except (json.JSONDecodeError, UnicodeDecodeError):
            if code:
                result["error"] = "native_backup_failure"
                return result
            raise _UsageError("unreadable_native_result") from None
        if code:
            result.update(_failure_metrics(payload))
        result.update(_backup_metrics(args.phase, payload))
    except _UsageError as exc:
        result.update(exit_code=2, error=str(exc))
    except FileExistsError:
        result.update(exit_code=2, error="private_operation_already_recorded")
    except Exception as exc:
        result.update(exit_code=result["exit_code"] or 2, error=type(exc).__name__)
    return result
