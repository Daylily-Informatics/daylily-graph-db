"""Offline Meridian holder decisions and writer receipts.

This module projects evidence from the owning operators. A decision never
executes SQL, issues an identifier, polls a registry or reopens a fence.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any, Literal, Self

from meridian_euid import base23
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from daylily_tapdb.governance import GovernanceContext, normalize_owner_repo_name
from daylily_tapdb.identity_inventory import validate_target
from daylily_tapdb.issuance import IssuanceProfile, profile_from_config
from daylily_tapdb.security_context import Attribution

_ENABLE = {"assign", "delegate", "reinstate", "transfer"}
_DISABLE = {"suspend", "retire"}
_RECEIPT = "tapdb-writer-grant/v1"
_TRANSFER = "tapdb-successor-transfer/v1"


class _Record(BaseModel):
    model_config = ConfigDict(
        frozen=True, strict=True, extra="forbid", hide_input_in_errors=True
    )

    @field_validator("*")
    @classmethod
    def exact_text(cls, value: Any) -> Any:
        if isinstance(value, str) and (not value or value.strip() != value):
            raise ValueError("An exact nonempty value is required")
        return value


class GrantWriter(_Record):
    """Holder's writer label plus the native inventory identity."""

    deployment_id: str
    deployment_environment: str
    engine_type: Literal["local", "compose", "aurora"]
    host: str
    port: int
    server_port: int | None = None
    database: str
    schema_name: str
    config_identity: str
    domain_code: str
    owner_repo_name: str

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        normalize_owner_repo_name(self.owner_repo_name)
        validate_target(self.target(), self.schema_name)
        return self

    def target(self) -> dict[str, Any]:
        return self.model_dump(
            exclude={"deployment_id", "deployment_environment"}, exclude_none=True
        )

    def require_config(self, cfg: Mapping[str, Any]) -> None:
        target = validate_target(
            {**cfg, "config_identity": cfg["config_path"]}, cfg["schema_name"]
        )
        if target != self.target():
            raise ValueError("Grant writer differs from the configured deployment")


class GrantDecision(_Record):
    """One holder decision about a SITE and APP for one allocator and writer."""

    decision_id: str
    action: Literal[
        "reserve",
        "assign",
        "delegate",
        "dispute",
        "suspend",
        "reinstate",
        "transfer",
        "retire",
    ]
    holder: str
    holder_policy_revision: str
    registry_revision: str
    grant_source: Literal["public", "private"]
    wire_version: str
    site: str
    app: str
    allocator_id: str
    writer: GrantWriter
    predecessor: GrantWriter | None = None

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        base23.require_version(self.wire_version)
        base23.validate_site(self.site)
        base23.validate_app(self.app)
        if self.action == "delegate" and self.grant_source != "private":
            raise ValueError("Private delegation requires a private grant")
        if (self.action == "transfer") != (self.predecessor is not None):
            raise ValueError("Only a transfer requires an explicit predecessor")
        if self.predecessor and (
            self.predecessor.deployment_id == self.writer.deployment_id
            or self.predecessor.target() == self.writer.target()
        ):
            raise ValueError("Transfer requires a distinct successor deployment")
        return self

    def scope(self) -> tuple[str, str, str, GrantWriter]:
        return self.site, self.app, self.allocator_id, self.writer

    @property
    def requests_issuance(self) -> bool:
        """Holder intent only. This cannot cause a writer to issue."""
        return self.action in _ENABLE

    def summary(self) -> dict[str, Any]:
        """Keep connection coordinates, paths and credentials out of status output."""
        return {
            **self.model_dump(exclude={"writer", "predecessor"}),
            "deployment_id": self.writer.deployment_id,
            "deployment_environment": self.writer.deployment_environment,
            "issuer_app_code": self.writer.owner_repo_name,
            "predecessor_deployment_id": (
                self.predecessor.deployment_id if self.predecessor else None
            ),
        }


def _writer_apps(profile: IssuanceProfile) -> set[str]:
    if profile.version != 2 or profile.role_prefixes is None:
        raise ValueError("A provisioned version 2 issuance profile is required")
    return profile.role_prefixes.prefixes()


def _authorize_local(
    cfg: Mapping[str, Any], decisions: Sequence[GrantDecision]
) -> IssuanceProfile:
    """Evaluate all named APPs under one provisioned registry snapshot."""
    profile = profile_from_config(cfg)
    apps = _writer_apps(profile)
    if not decisions or any(
        profile.spec_version != item.wire_version
        or profile.site != item.site
        or profile.registry_revision != item.registry_revision
        or item.app not in apps
        for item in decisions
    ):
        raise ValueError("Requested grant differs from the provisioned profile")
    context = GovernanceContext.for_config(cfg, profile)
    context.require_profile(profile)
    policy = context.effective_policy()
    if any(
        policy["deployment_environment"] != item.writer.deployment_environment
        for item in decisions
    ):
        raise ValueError("Grant environment differs from local holder policy")
    reserved = policy["policy"].get("reserved_for")
    if reserved is not None and any(reserved != item.holder for item in decisions):
        raise ValueError("Grant holder differs from the reserved SITE holder")
    return profile


def _restored_target(restore: Mapping[str, Any], writer: GrantWriter) -> None:
    if (
        restore.get("ok") is not True
        or restore.get("dry_run") is not False
        or restore.get("quarantined") is not False
        or restore.get("target_database") != writer.database
        or restore.get("target_schema") != writer.schema_name
        or not restore.get("receipt_id")
    ):
        raise ValueError("Expected a successful restore result for this destination")


def _handoff(
    decision: GrantDecision,
    restore: Mapping[str, Any] | None,
    *,
    apps: Sequence[str],
) -> dict[str, Any]:
    """Consume the owner restore result, never reconstruct sequence floors."""
    if decision.action != "transfer":
        if restore is not None:
            raise ValueError("A restored writer requires an explicit transfer")
        return {}
    if restore is None or decision.predecessor is None:
        raise ValueError("Transfer requires completed fenced source recovery")
    _restored_target(restore, decision.writer)
    plan = restore.get("plan")
    if not isinstance(plan, Mapping) or not isinstance(plan.get("recovery"), Mapping):
        raise ValueError(
            "Transfer requires the full restore result including plan.recovery"
        )
    recovery = plan["recovery"]
    source = recovery["recovery_source"]
    if (
        restore["historical_copy"] is not False
        or restore["principal_binding_required"] is not True
        or source["purpose"] != "fenced_source_recovery"
    ):
        raise ValueError("A copy or rehearsal cannot receive allocation authority")
    old = decision.predecessor.target()
    contract = source["source_contract"]
    family = source["recovery_family"]
    quarantine = recovery["quarantine_receipt"]
    if (
        not quarantine
        or quarantine["schema_version"] != "tapdb-writer-fence-takeover/v1"
        or quarantine["phase"] != "quarantined"
        or quarantine["target"] != old
        or contract["sequence_inventory"]["target"] != old
        or quarantine["physical_target"]
        != contract["sequence_inventory"]["physical_target"]
        or quarantine["recovery_family"] != family
        or contract["recovery_family"] != family
        or quarantine["source_receipts_dir"] != source["source_receipts_dir"]
        or not recovery.get("source_state_sha256")
        or not recovery.get("family_state_sha256")
    ):
        raise ValueError(
            "Transfer requires the predecessor quarantine and family history"
        )
    required = set(apps)
    allocations: dict[str, str] = {}
    for row in contract["sequence_inventory"]["sequences"]:
        mapping = row["mapping"]
        if mapping["kind"] != "prefix" or mapping["prefix"] not in required:
            continue
        app = mapping["prefix"]
        if app in allocations or not row["name"]:
            raise ValueError(
                "Each transferred APP must identify one original allocator"
            )
        allocations[app] = row["name"]
    if allocations.keys() != required or len(set(allocations.values())) != len(
        required
    ):
        raise ValueError("Each transferred APP must identify one original allocator")
    # The restore operator explicitly binds a relocation to a destination config.
    # Without that record a database name alone cannot identify another host.
    if "destination" not in recovery:
        raise ValueError("Transfer requires an explicit recovery destination")
    effective = {
        **recovery["destination"],
        "database": restore["target_database"],
        "schema_name": restore["target_schema"],
    }
    if validate_target(effective, effective["schema_name"]) != decision.writer.target():
        raise ValueError("Recovery belongs to another successor deployment")
    return {
        "recovery_family_id": family["family_id"],
        "source_receipts_dir": source["source_receipts_dir"],
        "source_intent_receipt_id": quarantine["intent_receipt_id"],
        "source_sequences": {app: allocations[app] for app in sorted(required)},
        "source_quarantine_sha256": quarantine["sha256"],
        "source_contract_sha256": contract["sha256"],
        "destination_receipts_dir": recovery["destination_receipts_dir"],
        "restore_receipt_id": restore["receipt_id"],
    }


class SuccessorTransfer(Mapping[str, Any]):
    """A complete holder-authorized writer transfer for one native bind.

    The existing native plan and result store the public mapping as private
    operator evidence. Raw request dictionaries cannot stand in for admission.
    """

    def __init__(
        self,
        cfg: Mapping[str, Any],
        *,
        decisions: Sequence[GrantDecision],
        restore_result: Mapping[str, Any],
    ) -> None:
        decisions = tuple(decisions)
        if (
            cfg.get("historical_copy_only")
            or not decisions
            or any(
                not isinstance(item, GrantDecision) or item.action != "transfer"
                for item in decisions
            )
        ):
            raise ValueError("Successor binding requires explicit writable transfers")
        first = decisions[0]
        if any(
            item.writer != first.writer or item.predecessor != first.predecessor
            for item in decisions
        ):
            raise ValueError("All decisions must share one predecessor and successor")
        if len({item.decision_id for item in decisions}) != len(decisions):
            raise ValueError("Each APP requires its own transfer decision ID")
        first.writer.require_config(cfg)
        profile = _authorize_local(cfg, decisions)
        apps = sorted(_writer_apps(profile))
        if sorted(item.app for item in decisions) != apps:
            raise ValueError("Provide exactly one transfer for every writable APP")
        self._writer = first.writer
        self._user = cfg["user"]
        self._profile = profile
        self._payload = {
            "format": _TRANSFER,
            "apps": apps,
            "decisions": {
                item.app: item.model_dump(mode="json", exclude_none=True)
                for item in sorted(decisions, key=lambda item: item.app)
            },
            **_handoff(first, restore_result, apps=apps),
        }

    def __getitem__(self, key: str) -> Any:
        return deepcopy(self._payload[key])

    def __iter__(self) -> Iterator[str]:
        return iter(self._payload)

    def __len__(self) -> int:
        return len(self._payload)

    def for_config(self, cfg: Mapping[str, Any]) -> dict[str, Any]:
        """Return detached evidence only for the approved writable target."""
        self._writer.require_config(cfg)
        if (
            cfg.get("historical_copy_only")
            or self._user != cfg["user"]
            or self._profile != profile_from_config(cfg)
        ):
            raise ValueError("Transfer belongs to another runtime principal or profile")
        return deepcopy(self._payload)


def bind_successor(
    cfg: Mapping[str, Any],
    *,
    decisions: Sequence[GrantDecision],
    restore_result: Mapping[str, Any],
    receipt_path: Path,
    apply: bool = False,
    preview_only: bool = False,
) -> dict[str, Any]:
    """Admit a transfer to the existing receipt-bound writer binding operator.

    The standard operator still owns the review, transaction and result files.
    Return its outcome unchanged so a reporting failure cannot undo a bind.
    """
    from daylily_tapdb.runtime_principal import bind_runtime_principal

    transfer = SuccessorTransfer(
        cfg, decisions=decisions, restore_result=restore_result
    )
    return bind_runtime_principal(
        cfg,
        receipt_path=receipt_path,
        apply=apply,
        preview_only=preview_only,
        successor_transfer=transfer,
    )


def _app_handoff(handoff: Mapping[str, Any], app: str) -> dict[str, str]:
    """A single writer receipt keeps just its own allocator and shared evidence."""
    evidence = dict(handoff)
    evidence["source_sequence"] = evidence.pop("source_sequences")[app]
    return evidence


def _application(
    cfg: Mapping[str, Any] | None,
    decision: GrantDecision,
    result: Mapping[str, Any],
    restore: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if decision.action in _DISABLE:
        # A domain may already be withdrawn. Never require another successful
        # lookup of that grant in order to record the existing emergency stop.
        operation = result.get("schema_version"), result.get("phase")
        if (
            restore is not None
            or operation
            not in {
                ("tapdb-writer-relocation-handoff/v1", "closed_for_relocation"),
                ("tapdb-writer-fence-takeover/v1", "quarantined"),
            }
            or result["target"] != decision.writer.target()
        ):
            raise ValueError(
                "Stopping issuance requires this writer's closure or quarantine"
            )
        return {
            "operation": result["phase"],
            "native_result_sha256": result["sha256"],
            "source_receipts_dir": result["source_receipts_dir"],
            "intent_receipt_id": result["intent_receipt_id"],
        }
    if not decision.requests_issuance:
        raise ValueError("Reservation or dispute alone confers no issuance authority")
    if cfg is None or cfg.get("historical_copy_only"):
        raise ValueError("Issuance requires an explicit writable deployment config")
    profile = _authorize_local(cfg, [decision])
    apps = sorted(_writer_apps(profile))
    handoff = _handoff(decision, restore, apps=apps)
    if result.get("status") != "applied":
        raise ValueError("Only an applied operator result records a local grant")
    decision.writer.require_config(result["target"])
    if result["target"]["user"] != cfg["user"]:
        raise ValueError("Result belongs to another runtime principal")
    if (result.get("format"), result.get("operation")) == (
        "tapdb-runtime-principal/v1",
        "bind",
    ):
        if result.get("read_only", False) is not False:
            raise ValueError("A reader binding cannot issue")
        applied = result["target"]["issuance_profile"]
    elif (
        result.get("format") == "tapdb-issuance-transition/v1"
        and result.get("operation") == "role-prefix-transition"
        and not handoff
    ):
        applied = result["new_profile"]
    else:
        raise ValueError("Expected a writer bind or a local role-prefix transition")
    if applied != profile.to_dict():
        raise ValueError("Applied profile differs from the configured writer grant")
    evidence = {}
    if handoff:
        transfer = result.get("successor_transfer")
        if (
            not isinstance(transfer, Mapping)
            or transfer.get("format") != _TRANSFER
            or transfer.get("apps") != apps
            or not isinstance(transfer.get("decisions"), Mapping)
            or set(transfer["decisions"]) != set(apps)
            or transfer["decisions"][decision.app]
            != decision.model_dump(mode="json", exclude_none=True)
            or any(transfer.get(key) != value for key, value in handoff.items())
            or not result.get("plan_sha256")
        ):
            raise ValueError(
                "Native bind does not cover this exact transfer and restore"
            )
        evidence = {
            "native_plan_sha256": result["plan_sha256"],
            "applied_decision_id": transfer["decisions"][decision.app]["decision_id"],
            "transfer_apps": apps,
            **_app_handoff(handoff, decision.app),
        }
    elif "successor_transfer" in result:
        raise ValueError("A successor bind can only record its transfer decisions")
    return {
        "operation": result["operation"],
        "native_result_sha256": result["sha256"],
        "native_applied_at": result["applied_at"],
        **evidence,
    }


def writer_grant_receipt(
    cfg: Mapping[str, Any] | None,
    *,
    decision: GrantDecision,
    attribution: Attribution,
    stage: Literal["acknowledged", "applied"],
    native_result: Mapping[str, Any] | None = None,
    restore_result: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Record delivery or an existing operator result without changing any grants."""
    if not isinstance(attribution, Attribution):
        raise ValueError("Explicit operator attribution is required")
    if cfg is not None:
        decision.writer.require_config(cfg)
    if stage == "acknowledged":
        if native_result is not None or restore_result is not None:
            raise ValueError("Acknowledgement does not apply operator results")
        evidence = None
    elif stage == "applied" and native_result is not None:
        evidence = _application(cfg, decision, native_result, restore_result)
    else:
        raise ValueError("An applied receipt requires the native operator result")
    return {
        "format": _RECEIPT,
        "stage": stage,
        "decision": decision.model_dump(exclude_none=True),
        "library_version": version("meridian-euid"),
        "recorded_at": datetime.now(UTC).isoformat(),
        "attribution": asdict(attribution),
        "evidence": evidence,
    }


def _receipt_decision(
    requested: GrantDecision, receipt: Mapping[str, Any], stage: str
) -> GrantDecision:
    if (
        receipt.get("format") != _RECEIPT
        or receipt.get("stage") != stage
        or not receipt.get("recorded_at")
        or not receipt.get("attribution")
    ):
        raise ValueError(f"Expected an {stage} writer grant receipt")
    decision = GrantDecision.model_validate(receipt["decision"])
    if requested.scope() != decision.scope():
        raise ValueError("Receipt belongs to another grant scope or writer")
    if requested.decision_id == decision.decision_id and requested != decision:
        raise ValueError("Conflicting records for the same holder decision")
    if stage == "applied":
        evidence = receipt["evidence"]
        if not isinstance(evidence, dict) or not evidence.get("native_result_sha256"):
            raise ValueError("Expected a native writer result reference")
        if decision.action == "transfer":
            apps = evidence.get("transfer_apps")
            if (
                not isinstance(apps, list)
                or decision.app not in apps
                or evidence.get("applied_decision_id") != decision.decision_id
                or not evidence.get("native_plan_sha256")
            ):
                raise ValueError("Missing applied successor decision or binding plan")
            if evidence["operation"] != "bind" or not all(
                evidence.get(key)
                for key in (
                    "restore_receipt_id",
                    "destination_receipts_dir",
                    "source_receipts_dir",
                    "source_intent_receipt_id",
                    "source_sequence",
                    "source_quarantine_sha256",
                    "source_contract_sha256",
                    "recovery_family_id",
                )
            ):
                raise ValueError("Missing transfer recovery evidence")
        elif decision.action in _DISABLE:
            if evidence["operation"] not in {"closed_for_relocation", "quarantined"}:
                raise ValueError("Missing writer stop evidence")
        elif decision.action not in _ENABLE or evidence["operation"] not in {
            "bind",
            "role-prefix-transition",
        }:
            raise ValueError("Expected a native grant application")
    return decision


def grant_status(
    requested: GrantDecision,
    *,
    reachability: Literal["reachable", "unreachable"],
    acknowledgement: Mapping[str, Any] | None = None,
    last_applied: Mapping[str, Any] | None = None,
    restore_result: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Report the caller's latest evidence. No clock or remote lookup is involved."""
    if reachability not in {"reachable", "unreachable"}:
        raise ValueError("Explicit writer reachability is required")
    acknowledged = False
    if acknowledgement is not None:
        acknowledged = (
            _receipt_decision(requested, acknowledgement, "acknowledged") == requested
        )
        if not acknowledged:
            raise ValueError("Acknowledgement belongs to a different decision")
    state = "unknown"
    applied = None
    if last_applied is not None:
        applied = _receipt_decision(requested, last_applied, "applied")
        state = "permitted" if applied.action in _ENABLE else "stopped"
    if restore_result is not None:
        _restored_target(restore_result, requested.writer)
        if applied is None:
            state = "restored_non_issuing"
        elif applied.action in _ENABLE:
            if applied.action != "transfer" or last_applied is None:
                raise ValueError(
                    "Restored copies cannot inherit an active grant receipt"
                )
            refs = _app_handoff(
                _handoff(applied, restore_result, apps=[applied.app]), applied.app
            )
            if any(
                last_applied["evidence"][key] != value for key, value in refs.items()
            ):
                raise ValueError("Transfer does not match this restore")
    return {
        "requested": requested.summary(),
        "requested_effect": (
            "permit"
            if requested.requests_issuance
            else "stop"
            if requested.action in _DISABLE
            else "no_issuance_authority"
        ),
        "delivery": (
            "applied"
            if applied == requested
            else "acknowledged"
            if acknowledged
            else "pending"
        ),
        "last_applied": applied.summary() if applied else None,
        "last_applied_library_version": (
            last_applied["library_version"] if last_applied else None
        ),
        "last_recorded_at": last_applied["recorded_at"] if last_applied else None,
        "last_local_state": state,
        "reachability": reachability,
        "enforcement": state if reachability == "reachable" else "unknown",
    }
