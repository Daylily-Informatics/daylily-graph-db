"""A single SQL successor for an interrupted, already recovered internal update."""

from pathlib import Path

from daylily_tapdb.migration_identity import read_json_receipt

from .state import Journal, RecoveryError


def pending_sql(log: Journal, plan: dict, attempt: int, release: str) -> dict:
    """Bind the proposal to the exact original request, recovery and committed work."""
    op = plan["operation"]
    state = log.current()
    row = log.operation(op)
    if (
        release != "20.0.5"
        or plan["release"] != "20.0.1"
        or plan["sql"]["release"] != plan["release"]
        or plan["mode"] != "internal"
        or plan["euid_cutoff"] != "frozen_source"
        or state.active != op
        or state.family != plan["family"]
        or state.member != plan["active_member"]
        or state.member != plan["destination"]
        or state.issuer != plan["previous_issuer"]
        or state.issuer != plan["target_issuer"]
        or row["request"] != plan
        or row["stage"] != "sql"
        or row["status"] != "pending"
        or row["attempt"] != attempt
        or log.sql_recovery(op) is not None
    ):
        raise RecoveryError("SQL replan requires the exact pending internal update")
    events = log.events(op)
    (recovered,) = [e for e in events if e["phase"] == "reservation_recovery"]
    recovery = recovered["detail"]["recovery"]
    choice = recovery["selection"]
    stopped = events[-1]
    if (
        choice["successor_release"] != "20.0.2"
        or choice["original_release"] != plan["release"]
        or choice["operation"] != op
        or choice["family"] != log.family
        or recovery["member"] != state.member
        or recovered["stage"] != "backup"
        or recovered["generation"] != choice["generation"] + 1
        or stopped["generation"] != state.generation
        or stopped["phase"] != "interrupted"
        or stopped["stage"] != "sql"
        or stopped["detail"]
        != {
            "attempt": attempt,
            "reason": "The installed SQL plan changed. Replan under the writer controls.",
        }
    ):
        raise RecoveryError(
            "SQL replan requires the preserved backup and pre-SQL interruption"
        )
    results = log.results(op)
    if set(results) != {"target_quarantine", "backup", "allocators"}:
        raise RecoveryError("SQL replan requires the original completed stages")
    backup, allocators = results["backup"], results["allocators"]
    if (
        any(r["member"] != state.member for r in results.values())
        or results["target_quarantine"]["status"] != "quarantined"
        or backup["pg_dump"] != 0
        or not backup["archive"]
        or allocators["release"] != "released"
        or backup["preserved_reservations"] != recovery["preserved_reservations"]
        or allocators["preserved_reservations"] != recovery["preserved_reservations"]
        or backup["euid_next"] != allocators["euid_next"]
    ):
        raise RecoveryError("SQL replan cannot replace a completed handoff")
    return {
        "format": "tapdb-sql-replan/v1",
        "operation": op,
        "family": log.family,
        "operator": log.actor,
        "generation": state.generation,
        "attempt": attempt,
        "recovery_generation": recovered["generation"],
        "original_release": plan["release"],
        "backup_release": choice["successor_release"],
        "successor_release": release,
        "original_plan": plan,
        "backup_recovery": recovery,
        "committed": results,
        "interruption": stopped,
    }


def approve_sql(context: dict, path: Path) -> dict:
    """The owner explicitly names the reviewed SQL, successor and interrupted attempt."""
    decision = read_json_receipt(path)
    proposal = read_json_receipt(Path(decision["proposal"]))
    sql = proposal["sql"]
    if (
        proposal != {**context, "sql": sql}
        or sql["release"] != context["successor_release"]
        or sql["status"] != "apply"
        or not isinstance(decision["authorization"], str)
        or not decision["authorization"].strip()
        or decision
        != {
            "format": "tapdb-sql-approval/v1",
            "proposal": decision["proposal"],
            "authorization": decision["authorization"],
            **{
                key: proposal[key]
                for key in (
                    "operation",
                    "family",
                    "generation",
                    "attempt",
                    "recovery_generation",
                    "original_release",
                    "backup_release",
                    "successor_release",
                    "sql",
                )
            },
        }
    ):
        raise RecoveryError(
            "SQL approval differs from the reviewed successor and checkpoint"
        )
    return {"proposal": proposal, "approval": decision, "decision": str(path)}
