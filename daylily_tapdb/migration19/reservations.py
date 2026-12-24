"""Preserve an unused next value proven by a prior native allocation."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from daylily_tapdb.backup.recovery import _member_identity
from daylily_tapdb.identity_inventory import validate_receipt
from daylily_tapdb.migration_identity import read_json_receipt
from daylily_tapdb.sequence_fence import read_fence_history
from daylily_tapdb.sequences import _validated_inventory

from .cutoff import cutoff_evidence, reserved_position
from .state import Journal, RecoveryError, _id


class Reservation(BaseModel):
    """The owner names both endpoints and the observed assignment, including null."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    assigned_floor: StrictInt | None
    advance_floor: StrictInt
    next_value: StrictInt


def _retired_reference(
    name: str,
    prior: dict,
    current: dict,
    prefix: str | None,
) -> bool:
    """A v1 to v2 upgrade clears just the external-reference profile column."""
    if not prefix or name != f"{prefix.lower()}_instance_seq":
        return False
    rows = {"source": "stored_rows", "table": "generic_instance"}
    binding = {
        "source": "external_reference_binding",
        "table": "tapdb_issuance_profile",
    }
    annotation = {
        "source": "catalog_annotation",
        "annotation": f"tapdb-prefix-binding/v1:{prefix}",
    }
    mapping = {"kind": "prefix", "prefix": prefix}
    return current["mapping"] == {
        **mapping,
        "evidence": [rows, annotation],
    } and prior == {
        **current,
        "mapping": {**mapping, "evidence": [rows, binding, annotation]},
    }


def from_archive(
    history: dict,
    current: dict,
    floors: dict,
    definitions: dict,
    selected: dict[str, Reservation],
    *,
    retired_reference_prefix: str | None = None,
) -> dict:
    """Use only the outgoing operator's proven intent and committed outcome."""
    # A no-op advance reserves the native next number even though the
    # sequence remains called at the preceding value. This is distinct from
    # the operator's explicit selection of *uncalled* positions.
    called = {
        s["name"]: s
        for s in current["sequences"]
        if s["mapping"]["kind"] == "prefix"
        and s["is_called"] is True
        and floors.get(s["name"]) == s["last_value"] + 1
    }
    if not selected and not called:
        if any(s["mapping"]["kind"] == "prefix" for s in current["sequences"]):
            cutoff_evidence("frozen_source", current, floors)
        return {}
    proof = history["positions"].get("committed_allocator")
    if not proof or _member_identity(proof["inventory"]) != history["member"]:
        raise RecoveryError("Select the original member's committed allocator evidence")
    if (
        not proof["commit_receipt_id"]
        or not proof["intent_receipt_id"]
        or not proof["plan_sha256"]
        or not proof["result_sha256"]
        or Path(proof["receipt"]).parent
        != Path(history["positions"]["archived_member"]["receipt"]).parent
    ):
        raise RecoveryError("Select the original allocator journal and receipt pair")
    advances = {row["name"]: row for row in proof["advances"]}
    if len(advances) != len(proof["advances"]):
        raise RecoveryError("Duplicate original allocator advance")
    previous = _validated_inventory(proof["inventory"])
    positions = dict(selected)
    for name, state in called.items():
        value = floors[name]
        old = previous.get(name)
        if (
            name in selected
            or old is None
            or old["is_called"] is not True
            or {"name": name, "value": value, "source": "sequence_advance_intent"}
            not in history["floors"]
            or advances.get(name)
            != {
                "name": name,
                "floor": state["last_value"],
                "next_value": value,
            }
        ):
            raise RecoveryError(
                "Called prefix lacks the exact committed native reservation"
            )
        positions[name] = Reservation(
            assigned_floor=state["assigned_floor"],
            advance_floor=state["last_value"],
            next_value=value,
        )
    for name, wanted in selected.items():
        if advances.get(name) != {
            "name": name,
            "floor": wanted.advance_floor,
            "next_value": wanted.next_value,
        }:
            raise RecoveryError(
                "Reservation has no matching original committed advance"
            )
    return confirm_positions(
        positions,
        previous,
        current,
        floors,
        definitions,
        called_names=set(called),
        retired_reference_prefix=retired_reference_prefix,
    )


def confirm_positions(
    selected: dict[str, Reservation],
    previous: dict,
    current: dict,
    floors: dict,
    definitions: dict,
    *,
    called_names: set[str] | None = None,
    retired_reference_prefix: str | None = None,
) -> dict:
    """Match each exception to both snapshots and the immutable family limits."""
    now = _validated_inventory(current)
    preserved = {}
    for name, wanted in selected.items():
        if name not in previous or name not in now:
            raise RecoveryError("Missing evidence for a reserved generator")
        if previous[name]["is_called"] and (
            not called_names or name not in called_names
        ):
            raise RecoveryError(
                "Called prefix lacks the exact committed native reservation"
            )
        args = (floors.get(name), wanted.next_value, wanted.advance_floor)
        prior = reserved_position(previous[name], *args)
        position = reserved_position(now[name], *args)
        if (
            (
                prior != position
                and not (
                    called_names
                    and name in called_names
                    and _retired_reference(
                        name, prior, position, retired_reference_prefix
                    )
                )
            )
            or position["definition"] != definitions.get(name)
            or any(position[k] != v for k, v in wanted.model_dump().items())
        ):
            raise RecoveryError("Prior and current reservations must match exactly")
        preserved[name] = position
    # All other prefixes must meet the ordinary frozen-source rules. No
    # partial exception list or numeric cutoff can silently cover a gap.
    cutoff_evidence("frozen_source", current, floors, preserved=preserved)
    return preserved


class BackupRecovery(BaseModel):
    """A specific release successor for one interrupted, pre-export backup."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    format: Literal["tapdb-preserved-backup/v1"]
    original_release: Literal["20.0.1"]
    successor_release: str
    family: str
    operation: str
    generation: StrictInt
    attempt: StrictInt
    authorization: str
    prior_operation: str
    prior_receipt: Path
    inventory: Path
    reservations: dict[str, Reservation] = Field(min_length=1)

    def review(self, log: Journal, plan: dict, release: str, attempt: int) -> dict:
        state = log.current()
        row = log.operation(_id(self.operation))
        member = state.member
        if (
            not self.authorization.strip()
            or not release.startswith("20.0.")
            or not release[5:].isdigit()
            or int(release[5:]) <= 1
            or self.successor_release != release
            or self.original_release == release
            or plan["release"] != self.original_release
            or plan["mode"] != "internal"
            or plan["euid_cutoff"] != "frozen_source"
            or plan["active_member"] != member
            or plan["destination"] != member
            or plan["operation"] != self.operation
            or plan["family"] != self.family
            or state.family != self.family
            or state.active != self.operation
            or state.generation != self.generation
            or state.issuer != plan["previous_issuer"]
            or row["request"] != plan
            or row["status"] != "pending"
            or row["stage"] != "backup"
            or row["attempt"] != self.attempt
            or self.attempt != attempt
        ):
            raise RecoveryError(
                "Recovery requires the exact pending backup and release"
            )
        committed = log.results(self.operation)
        stop = log.events(self.operation)[-1]
        if (
            set(committed) != {"target_quarantine"}
            or committed["target_quarantine"]["status"] != "quarantined"
            or committed["target_quarantine"]["member"] != member
            or stop["phase"] != "interrupted"
            or stop["stage"] != "backup"
            or stop["detail"]["attempt"] != attempt
            or stop["detail"]["reason"]
            not in {
                f"{name} has ambiguous consumption. Supply an independently reviewed euid_cutoff"
                for name in self.reservations
            }
        ):
            raise RecoveryError("Require a quarantined pre-export ambiguity")

        prior = log.operation(_id(self.prior_operation))
        result = log.results(self.prior_operation)["allocators"]
        if (
            prior["status"] != "completed"
            or prior["request"]["family"] != self.family
            or prior["request"]["release"] != "19.0.1"
            or result["member"] != member
            or result["release"] != "released"
            or self.prior_receipt.parent != Path(result["fence"])
            or not self.prior_receipt.is_absolute()
        ):
            raise RecoveryError("Select the original committed allocator handoff")
        entries, _ = read_fence_history(self.prior_receipt.parent)
        selected = [entry for entry in entries if entry.path == self.prior_receipt]
        if len(selected) != 1:
            raise RecoveryError("Select one original fence release intent")
        intent = selected[0]
        detail = intent.detail
        applied = detail["committed_result"]
        validate_receipt(applied, "tapdb-sequence-apply/v1")
        if (
            intent.operation != "sequence_writer_fence"
            or detail["phase"] != "release_intent"
            or applied["phase"] != "committed"
            or detail["result_sha256"] != applied["sha256"]
            or not any(
                e.operation == "sequence_writer_fence"
                and e.detail["phase"] == "released"
                and e.detail["receipt"]["intent_receipt_id"] == intent.receipt_id
                and e.detail["receipt"]["result_sha256"] == applied["sha256"]
                for e in entries
            )
        ):
            raise RecoveryError("Require the committed and released native result")
        (advance_intent,) = [
            e
            for e in entries
            if e.operation == "sequence_advance"
            and e.detail["phase"] == "intent"
            and e.receipt_id == applied["intent_receipt_id"]
        ]
        (advance_commit,) = [
            e
            for e in entries
            if e.operation == "sequence_advance"
            and e.detail["phase"] == "committed"
            and e.detail["result"] == applied
        ]
        native_plan = advance_intent.detail["plan"]
        if (
            not advance_intent.sequence < advance_commit.sequence < intent.sequence
            or native_plan["sha256"] != applied["plan_sha256"]
            or native_plan["advances"] != result["advances"]
            or _member_identity(native_plan["inventory"]) != member
        ):
            raise RecoveryError(
                "Prior intent, commit and fence must identify one handoff"
            )
        previous = applied["inventory"]
        current = read_json_receipt(self.inventory)
        if (
            _member_identity(previous) != member
            or _member_identity(current) != member
            or current["sequence_mappings"] != plan["target"]["sequence_mappings"]
        ):
            raise RecoveryError("Reservation evidence differs from the planned member")
        advances = {advance["name"]: advance for advance in result["advances"]}
        prior_events = log.events(self.prior_operation)
        (intent_generation,) = [
            event["generation"]
            for event in prior_events
            if event["stage"] == "allocators"
            and event["phase"] == "intent"
            and event["detail"]["attempt"] == result["attempt"]
        ]
        owned = {
            name: value
            for event in prior_events
            if event["stage"] == "allocators"
            and event["phase"] == "reserved"
            and event["generation"] > intent_generation
            for name, value in event["detail"]["floors"].items()
        }
        if prior_events[-1]["generation"] != plan["generation"]:
            raise RecoveryError(
                "An intervening operation superseded the allocator handoff"
            )
        for name, wanted in self.reservations.items():
            reservation = {
                "name": name,
                "value": wanted.next_value,
                "source": "sequence_advance_intent",
            }
            if (
                reservation not in advance_intent.detail["floors"]
                or reservation not in applied["floors"]
            ):
                raise RecoveryError(
                    "The prior native intent did not own this reservation"
                )
            if owned.get(name) != wanted.next_value or advances.get(name) != {
                "name": name,
                "floor": wanted.advance_floor,
                "next_value": wanted.next_value,
            }:
                raise RecoveryError("No committed advance for the selected reservation")
        positions = confirm_positions(
            self.reservations,
            _validated_inventory(previous),
            current,
            state.floors,
            state.definitions,
        )
        return {
            "selection": self.model_dump(mode="json"),
            "member": member,
            "inventory_sha256": current["sha256"],
            "prior_result_sha256": applied["sha256"],
            "prior_intent": advance_intent.receipt_id,
            "prior_commit": advance_commit.receipt_id,
            "preserved_reservations": positions,
        }
