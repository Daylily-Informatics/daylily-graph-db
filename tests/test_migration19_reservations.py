"""An unchanged, called sequence can own the next reservation on adoption."""

import pytest

from daylily_tapdb.migration19 import RecoveryError
from daylily_tapdb.migration19.cutoff import cutoff_evidence, verify_handoff
from daylily_tapdb.migration19.reservations import from_archive
from daylily_tapdb.sequences import build_sequence_advance_plan, sequence_definition
from tests.test_sequence_protection import inventory, state

NAME = "gx_instance_seq"


@pytest.fixture
def adoption(tmp_path):
    seq = state(
        name=NAME,
        mapping={"kind": "prefix", "prefix": "GX"},
        increment_by=1,
        min_value=1,
        start_value=1,
        last_value=33,
        allocated_floor=33,
        is_called=True,
        assigned_floor=4,
    )
    current = inventory(seq)
    proof = {
        "inventory": current,
        "receipt": str(tmp_path / "commit.json"),
        "commit_receipt_id": "commit",
        "intent_receipt_id": "intent",
        "plan_sha256": "plan",
        "result_sha256": "result",
        "advances": [{"name": NAME, "floor": 33, "next_value": 34}],
    }
    history = {
        "member": {k: current[k] for k in ("target", "physical_target")},
        "positions": {
            "committed_allocator": proof,
            "archived_member": {"receipt": str(tmp_path / "member.json")},
        },
        "floors": [{"name": NAME, "value": 34, "source": "sequence_advance_intent"}],
    }
    return dict(
        history=history,
        current=current,
        floors={NAME: 34},
        definitions={NAME: sequence_definition(seq)},
        selected={},
    )


@pytest.mark.parametrize(
    "change",
    [
        None,
        "no_upgrade",
        "wrong_prefix",
        "wrong_table",
        "missing_rows",
        "annotation",
        "assignment",
    ],
)
def test_called_reference_retirement_preserves_both_mappings(adoption, change):
    seq = adoption["current"]["sequences"][0]
    rows = {"source": "stored_rows", "table": "generic_instance"}
    binding = {
        "source": "external_reference_binding",
        "table": "tapdb_issuance_profile",
    }
    annotation = {
        "source": "catalog_annotation",
        "annotation": "tapdb-prefix-binding/v1:GX",
    }
    before = {**seq["mapping"], "evidence": [rows, binding, annotation]}
    after = {**seq["mapping"], "evidence": [rows, annotation]}
    prefix = "GX"
    if change == "no_upgrade":
        prefix = None
    elif change == "wrong_prefix":
        prefix = "TX"
    elif change == "wrong_table":
        binding["table"] = "other"
    elif change == "missing_rows":
        after["evidence"] = [annotation]
    elif change == "annotation":
        after["evidence"] = [
            rows,
            {**annotation, "annotation": "tapdb-prefix-binding/v1:TX"},
        ]
    proof = adoption["history"]["positions"]["committed_allocator"]
    proof["inventory"] = inventory(dict(seq, mapping=before))
    current = dict(seq, mapping=after)
    if change == "assignment":
        current["assigned_floor"] += 1
    adoption["current"] = inventory(current)
    if change:
        with pytest.raises(RecoveryError):
            from_archive(**adoption, retired_reference_prefix=prefix)
        return
    saved = from_archive(**adoption, retired_reference_prefix=prefix)
    assert proof["inventory"]["sequences"][0]["mapping"] == before
    assert saved[NAME]["mapping"] == after
    verify_handoff(adoption["current"], {NAME: 34}, preserved=saved)
    with pytest.raises(RecoveryError):
        verify_handoff(proof["inventory"], {NAME: 34}, preserved=saved)


def test_noop_advance_keeps_called_position_through_binding(adoption):
    current, floors = adoption["current"], adoption["floors"]
    with pytest.raises(RecoveryError, match="already reserved"):
        cutoff_evidence("frozen_source", current, floors)
    saved = from_archive(**adoption)
    assert saved[NAME]["called_floor"] == 33
    assert adoption["selected"] == {}
    backup = cutoff_evidence("frozen_source", current, floors, preserved=saved)
    assert backup["euid_cutoff"] == {}
    plan = build_sequence_advance_plan(
        current,
        floors=[
            {
                "name": NAME,
                "value": saved[NAME]["advance_floor"],
                "source": "committed-reservation",
            }
        ],
    )
    allocated = cutoff_evidence(
        backup["euid_cutoff"],
        current,
        floors,
        preserved=saved,
        advances=plan["advances"],
    )
    assert allocated["euid_next"] == {NAME: 34}
    verify_handoff(current, allocated["euid_next"], preserved=saved)
    restart = dict(
        current["sequences"][0], is_called=False, last_value=34, allocated_floor=None
    )
    with pytest.raises(RecoveryError):
        verify_handoff(inventory(restart), allocated["euid_next"], preserved=saved)


@pytest.mark.parametrize(
    "change",
    [
        "advance",
        "source",
        "higher",
        "assignment",
        "called",
        "cache",
        "mapping",
        "duplicate",
    ],
)
def test_missing_or_changed_native_proof_is_rejected(adoption, change):
    history = adoption["history"]
    proof = history["positions"]["committed_allocator"]
    if change == "advance":
        proof["advances"][0]["floor"] = 32
    elif change == "source":
        history["floors"][0]["source"] = "unrelated"
    elif change == "higher":
        adoption["floors"][NAME] = 35
    elif change == "duplicate":
        proof["advances"] *= 2
    else:
        update = {
            "assignment": {"assigned_floor": 5},
            "called": {"is_called": False, "last_value": 34, "allocated_floor": None},
            "cache": {"cache_size": 2},
            "mapping": {"mapping": {"kind": "prefix", "prefix": "TX"}},
        }[change]
        proof["inventory"] = inventory(
            {**adoption["current"]["sequences"][0], **update}
        )
    with pytest.raises(RecoveryError):
        from_archive(**adoption)
