"""Require reviewed M-site allocators at allocation and final handoff."""

import pytest

from daylily_tapdb.issuance import IssuanceProfile
from daylily_tapdb.migration19.cutoff import (
    cutoff_evidence,
    require_profile_allocators,
    reviewed_request,
    verify_handoff,
)
from daylily_tapdb.migration19.state import RecoveryError
from daylily_tapdb.role_prefixes import RolePrefixes
from daylily_tapdb.sequences import SequenceProtectionError
from tests.test_sequence_protection import state


@pytest.mark.parametrize("name", [" ", "ax_instance_seq\n", 1])
def test_invalid_generator_names_cannot_be_reviewed(name):
    with pytest.raises(RecoveryError, match="exact generator names"):
        reviewed_request({name: 8})


def test_routed_instances_need_their_own_reviewed_generator():
    profile = IssuanceProfile(
        version=2,
        mode="canonical",
        site="M",
        spec_version="2.0.0",
        registry_revision="test-revision",
        role_prefixes=RolePrefixes("GX", "TX", "LX", {"message/webhook": "AX"}),
    )
    reviewed = {"gx_instance_seq": 8, "tx_instance_seq": 3, "lx_instance_seq": None}
    with pytest.raises(RecoveryError, match="ax_instance_seq outside euid_cutoff"):
        require_profile_allocators(profile, reviewed)
    require_profile_allocators(profile, {**reviewed, "ax_instance_seq": None})


def test_historical_external_reference_allocator_cannot_be_omitted():
    profile = IssuanceProfile(1, "canonical", external_reference_prefix="AX")
    reviewed = {
        f"{p.lower()}_instance_seq": None for p in profile.identity_prefixes().values()
    }
    with pytest.raises(RecoveryError, match="ax_instance_seq outside euid_cutoff"):
        require_profile_allocators(profile, reviewed)


def test_allocation_cannot_recapture_a_frozen_source():
    with pytest.raises(RecoveryError, match="recorded backup cutoff"):
        cutoff_evidence("frozen_source", {"sequences": []}, {}, advances=[])


def test_handoff_rejects_generator_loss():
    with pytest.raises(RecoveryError, match="generator coverage changed"):
        verify_handoff(
            {"sequences": [], "missing_generators": []}, {"ax_instance_seq": 9}
        )


def test_exhaustion_remains_a_recovery_error_at_both_boundaries():
    seq = state(
        name="ax_instance_seq",
        mapping={"kind": "prefix", "prefix": "AX"},
        increment_by=1,
        max_value=8,
        last_value=8,
    )
    inventory = {"sequences": [seq], "missing_generators": []}
    with pytest.raises(
        RecoveryError, match="Cannot continue ax_instance_seq.*exhausted"
    ) as allocation:
        cutoff_evidence({"ax_instance_seq": 8}, inventory, {})
    with pytest.raises(
        RecoveryError, match="Cannot verify ax_instance_seq.*exhausted"
    ) as handoff:
        verify_handoff(inventory, {"ax_instance_seq": 9})
    assert isinstance(allocation.value.__cause__, SequenceProtectionError)
    assert isinstance(handoff.value.__cause__, SequenceProtectionError)
