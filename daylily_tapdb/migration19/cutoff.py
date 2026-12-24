"""Exact EUID continuity from the quiesced member's existing allocator evidence."""

from __future__ import annotations

from typing import Literal

from daylily_tapdb.issuance import IssuanceProfile
from daylily_tapdb.sequences import (
    SequenceProtectionError,
    sequence_definition,
    sequence_next_value,
)

from .state import RecoveryError

EuidCutoff = dict[str, int | None]
CutoffRequest = EuidCutoff | Literal["frozen_source"]


def reviewed_request(value: object) -> CutoffRequest:
    """Only an explicit owner selection can designate the stopped original."""
    if value == "frozen_source":
        return "frozen_source"
    return reviewed_cutoff(value)


def reviewed_cutoff(value: object) -> EuidCutoff:
    """Validate before coercion, including plans supplied again on resume."""
    if not isinstance(value, dict) or not value:
        raise RecoveryError("euid_cutoff requires a nonempty generator mapping")
    for name, issued in value.items():
        if not isinstance(name, str) or not name.strip() or not name.isprintable():
            raise RecoveryError("euid_cutoff requires exact generator names")
        if issued is not None and (type(issued) is not int or issued < 1):
            raise RecoveryError(
                f"euid_cutoff for {name} requires a positive integer or null"
            )
    return dict(value)


def require_profile_allocators(profile: IssuanceProfile, cutoff: EuidCutoff) -> None:
    """An issuance transition must not provision a new, unreviewed generator."""
    prefixes = set(profile.identity_prefixes().values())
    if profile.role_prefixes is not None:
        prefixes.update(profile.role_prefixes.prefixes())
    elif profile.external_reference_prefix:
        prefixes.add(profile.external_reference_prefix)
    for prefix in sorted(prefixes):
        name = f"{prefix.lower()}_instance_seq"
        if name not in cutoff:
            raise RecoveryError(f"Target issuer requires {name} outside euid_cutoff")


def _frozen_position(state: dict) -> int | None:
    """Never promote an assigned row or a cached reservation to a consumption record."""
    allocated = state["allocated_floor"]
    assigned = state["assigned_floor"]
    if state["is_called"]:
        if (
            state["cache_size"] == 1
            and allocated == state["last_value"]
            and (assigned is None or assigned <= allocated)
        ):
            return allocated
    elif (
        allocated is None
        and assigned is None
        and state["last_value"] == state["start_value"]
    ):
        return None
    raise RecoveryError(
        f"{state['name']} has ambiguous consumption. Supply an independently reviewed euid_cutoff"
    )


def reserved_position(
    state: dict, floor: int | None, next_value: int, advance_floor: int
) -> dict:
    """Retain the exact native position, distinguishing a call from a restart."""
    assigned = state["assigned_floor"]
    called = state["is_called"]
    if called is True:
        if (
            state["allocated_floor"] != state["last_value"]
            or state["last_value"] != advance_floor
            or advance_floor + 1 != next_value
        ):
            raise RecoveryError("Called prefix differs from the committed allocation")
    elif called is not False or state["allocated_floor"] is not None:
        raise RecoveryError("Expected an unchanged, reserved, uncalled next value")
    if (
        type(next_value) is not int
        or type(floor) is not int
        or state["mapping"]["kind"] != "prefix"
        or state["cache_size"] != 1
        or state["increment_by"] != 1
        or type(advance_floor) is not int
        or not 0 <= advance_floor < next_value
        or sequence_next_value(state) != next_value
        or floor != next_value
        or (assigned is not None and assigned > advance_floor)
    ):
        raise RecoveryError("Expected an unchanged, reserved, uncalled next value")
    return {
        **({"called_floor": advance_floor} if called else {}),
        "definition": sequence_definition(state),
        "mapping": state["mapping"],
        "assigned_floor": assigned,
        "advance_floor": advance_floor,
        "retained_floor": floor,
        "next_value": next_value,
    }


def verify_handoff(
    inventory: dict, expected: dict[str, int], *, preserved: dict | None = None
) -> None:
    """Inspect the final position without drawing or reserving another number."""
    prefixes = {
        s["name"]: s for s in inventory["sequences"] if s["mapping"]["kind"] == "prefix"
    }
    if inventory["missing_generators"] or prefixes.keys() != expected.keys():
        raise RecoveryError("EUID generator coverage changed before binding completed")
    for name, want in expected.items():
        state = prefixes[name]
        if preserved and name in preserved:
            prior = preserved[name]
            if (
                reserved_position(
                    state, prior["retained_floor"], want, prior["advance_floor"]
                )
                != prior
            ):
                raise RecoveryError("Preserved reservation changed before binding")
        try:
            actual = sequence_next_value(state)
        except SequenceProtectionError as exc:
            raise RecoveryError(f"Cannot verify {name}: {exc}") from exc
        assigned = state["assigned_floor"]
        if (
            state["increment_by"] != 1
            or actual != want
            or (assigned is not None and assigned >= want)
        ):
            raise RecoveryError(f"{name} no longer has the reviewed next value {want}")


def _consumed(state: dict) -> int | None:
    # A cache block's end is reserved, not evidence of its consumption.
    high = state["assigned_floor"]
    allocated = state["allocated_floor"]
    if state["cache_size"] == 1 and allocated is not None:
        high = allocated if high is None else max(high, allocated)
    return high


def cutoff_evidence(
    cutoff: CutoffRequest,
    inventory: dict,
    retained: dict[str, int],
    *,
    advances: list[dict] | None = None,
    preserved: dict | None = None,
) -> dict:
    """Use the existing source or allocator snapshot without drawing a value."""
    prefixes = {
        s["name"]: s for s in inventory["sequences"] if s["mapping"]["kind"] == "prefix"
    }
    reserved = {} if preserved is None else preserved
    if reserved.keys() - prefixes.keys():
        raise RecoveryError("Missing a previously reserved prefix")
    if cutoff == "frozen_source":
        if advances is not None:
            raise RecoveryError("Allocation requires the recorded backup cutoff")
        cutoff = {
            name: _frozen_position(s)
            for name, s in prefixes.items()
            if name not in reserved
        }
        if cutoff or not reserved:
            cutoff = reviewed_cutoff(cutoff)
    ordinary = prefixes.keys() - reserved.keys()
    if ordinary != cutoff.keys():
        missing = sorted(ordinary - cutoff.keys())
        extra = sorted(cutoff.keys() - ordinary)
        raise RecoveryError(
            f"euid_cutoff coverage differs. Unlisted generators {missing}, "
            f"missing or non-prefix generators {extra}"
        )
    proposed = (
        {a["name"]: a["next_value"] for a in advances} if advances is not None else None
    )
    expected = {}
    evidence = {}
    for name, prior in reserved.items():
        want = prior["next_value"]
        if reserved_position(
            prefixes[name], retained.get(name), want, prior["advance_floor"]
        ) != prior or (proposed is not None and proposed.get(name) != want):
            raise RecoveryError("Preserved reservation differs from approved position")
        expected[name] = want
    for name, issued in cutoff.items():
        state = prefixes[name]
        if state["increment_by"] != 1:
            raise RecoveryError(
                f"Exact EUID succession requires increment 1 for {name}"
            )
        try:
            current = sequence_next_value(state)
        except SequenceProtectionError as exc:
            raise RecoveryError(f"Cannot continue {name}: {exc}") from exc
        assigned, allocated = state["assigned_floor"], state["allocated_floor"]
        high = _consumed(state)
        if high != issued:
            raise RecoveryError(
                f"euid_cutoff for {name} is {issued}, observed consumed high-water is {high}"
            )
        want = state["start_value"] if issued is None else issued + 1
        floor = retained.get(name)
        if floor is not None and floor >= want:
            raise RecoveryError(
                f"{name} requires next value {want}, recovery already reserved through {floor}"
            )
        if current > want or want > state["max_value"]:
            raise RecoveryError(
                f"{name} cannot issue {want} safely. Native next value is {current}"
            )
        if proposed is not None and proposed.get(name) != want:
            raise RecoveryError(
                f"{name} requires next value {want}, allocator planned {proposed.get(name)}"
            )
        expected[name] = want
        evidence[name] = {
            "assigned_floor": assigned,
            "allocated_floor": allocated,
            "cache_size": state["cache_size"],
            "retained_floor": floor,
            "native_next": current,
        }
    return {
        "euid_cutoff": cutoff,
        "euid_next": expected,
        "euid_evidence": evidence,
        **({"preserved_reservations": reserved} if reserved else {}),
    }
