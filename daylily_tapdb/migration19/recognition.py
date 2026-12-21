"""Recognize an applied registry revision on the same in-place member."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from ipaddress import ip_address
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from daylily_tapdb.issuance import IssuanceProfile
from daylily_tapdb.issuance_lifecycle import _FORMAT
from daylily_tapdb.migration_identity import read_json_receipt
from daylily_tapdb.runtime_principal import _seal
from daylily_tapdb.security_context import Attribution

from .postgres import Endpoint
from .state import RecoveryError, State


def _same_host(pin: str, server_address: str) -> bool:
    """PostgreSQL may render the server's inet value with its host mask."""
    if not isinstance(pin, str) or not isinstance(server_address, str):
        return False
    address, slash, prefix = server_address.partition("/")
    try:
        host = ip_address(address)
        if slash and prefix != str(host.max_prefixlen):
            return False
        return ip_address(pin) == host
    except ValueError:
        return False


class AppliedIssuerTransition(BaseModel):
    """An explicit selection of the two original native receipts."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    plan: Path
    result: Path
    generation: int = Field(strict=True, ge=0)

    def review(
        self, endpoint: Endpoint, member: dict, generation: int
    ) -> ReviewedTransition:
        if type(generation) is not int or generation != self.generation:
            raise RecoveryError("Issuer transition generation differs from checkpoint")
        if member["target"] != endpoint.target():
            raise RecoveryError("Issuer transition requires the same active member")
        try:
            plan = read_json_receipt(self.plan)
            result = read_json_receipt(self.result)
            _require_pair(plan, result)
            previous = IssuanceProfile.from_mapping(result["previous_profile"])
            installed = IssuanceProfile.from_mapping(result["new_profile"])
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise RecoveryError(
                "Invalid original issuer transition plan or result"
            ) from exc
        if (
            previous.version != 2
            or previous == installed
            or {**previous.to_dict(), "registry_revision": installed.registry_revision}
            != installed.to_dict()
        ):
            raise RecoveryError("Only a registry revision change can be recognized")

        config = endpoint.identity()["config"]
        if config["issuance_profile"] == previous.to_dict():
            raise RecoveryError("Target still selects the superseded issuer")
        expected = {**config, "issuance_profile": previous.to_dict()}
        recorded = plan["target"]
        # As in runtime_member, maintenance may pin a previously unpinned
        # route. Both receipts and the connection must name the same server.
        if (
            config["engine_type"] == "aurora"
            and recorded.get("hostaddr") == ""
            and _same_host(
                config["hostaddr"], member["physical_target"]["server_address"]
            )
        ):
            expected["hostaddr"] = ""
        if (
            recorded != expected
            or plan["physical_target"] != member["physical_target"]
            or plan["operator"] != config["operator_user"]
        ):
            raise RecoveryError("Issuer transition target or binding differs")
        evidence = {
            "plan": str(self.plan),
            "result": str(self.result),
            "generation": self.generation,
            "plan_sha256": plan["sha256"],
            "result_sha256": result["sha256"],
            "previous_profile": previous.to_dict(),
            "new_profile": installed.to_dict(),
            "applied_at": result["applied_at"],
        }
        return ReviewedTransition(endpoint, member, evidence)


def _require_pair(plan: dict, result: dict, *, format_change: bool = False) -> None:
    """Consume the issuance operation's native seals and plan reference."""
    if (
        plan != _seal(plan)
        or result != _seal(result)
        or plan["format"] != _FORMAT
        or plan["operation"] != "role-prefix-transition"
        or plan["status"] != "planned"
        or result["status"] != "applied"
        or result["plan_sha256"] != plan["sha256"]
        or plan["expected_profile"] != result["previous_profile"]
        or plan["euid_format"]["changes"] is not format_change
        or not isinstance(plan["target"], dict)
        or not plan["physical_target"]
        or not plan["native_version"]
        or datetime.fromisoformat(result["applied_at"]).tzinfo is None
    ):
        raise ValueError("Expected an applied native issuer transition")
    Attribution(**plan["attribution"])
    for key in (
        "format",
        "operation",
        "native_version",
        "target",
        "physical_target",
        "operator",
        "attribution",
        "euid_format",
        "new_profile",
    ):
        if plan[key] != result[key]:
            raise ValueError("Mismatched issuer transition receipts")


@dataclass(frozen=True)
class ReviewedTransition:
    endpoint: Endpoint
    member: dict
    evidence: dict[str, Any]

    def inspect(self, state: State, *, planning: bool) -> dict:
        """Use the idle checkpoint only before acceptance, never on resume."""
        if (
            state.active is not None
            or state.generation != self.evidence["generation"]
            or state.member != self.member
            or state.issuer != self.evidence["previous_profile"]
        ):
            raise RecoveryError("Issuer transition does not match the idle checkpoint")
        return self.endpoint.inspect_transition(
            self.member, self.evidence["new_profile"], planning=planning
        )
