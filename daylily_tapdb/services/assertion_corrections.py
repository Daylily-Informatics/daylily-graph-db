"""Withdraw one disputed input and assert its replacement atomically.

An owner binds this service to a rule and an authenticated caller. Ordinary
retractions continue to use HistoryService.plan_correction/apply_correction.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated, Any
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import or_
from sqlalchemy.orm import aliased

from daylily_tapdb.euid import exact_euid_key
from daylily_tapdb.graph_contracts.v0 import (
    V0_CONTRACT,
    is_strict_canonical_edge_type,
    v0_edge_metadata_from_lineage,
)
from daylily_tapdb.history import HistoryError, HistoryService, _canonical
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage
from daylily_tapdb.revisions import (
    RevisionConflict,
    apply_guarded_fields,
    lock_records,
    require_revision,
)
from daylily_tapdb.semantics import NativeRule, Role, SemanticRegistry
from daylily_tapdb.semantics.selection import active_binding
from daylily_tapdb.services.gui_lineage import _new_lineage
from daylily_tapdb.services.object_operations import _reject_service_owned_mutation

Instance = generic_instance
Edge = generic_instance_lineage


class _Command(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Observed(_Command):
    euid: Annotated[str, AfterValidator(exact_euid_key)]
    revision: int = Field(ge=0)


class Replacement(_Command):
    operation_id: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    rule_version: str = Field(min_length=1)
    assertion: Observed
    previous: Observed
    replacement: Observed
    consumer: Observed
    evidence: list[Observed] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_evidence(self):
        if len({item.euid for item in self.evidence}) != len(self.evidence):
            raise ValueError("duplicate supporting evidence")
        return self


@dataclass(frozen=True)
class InputRule:
    """One physical input slot bound to the owner's installed semantic registry."""

    owner: str
    registry: SemanticRegistry
    predicate: str
    max_inputs: int | None
    bindings: tuple[NativeRule, ...] = field(init=False)
    input_role: Role = field(init=False)
    consumer_role: Role = field(init=False)

    @property
    def version(self) -> str:
        return self.registry.version

    def __post_init__(self):
        if not self.owner or self.owner.strip() != self.owner:
            raise ValueError("required exact owner")
        if self.max_inputs is not None and (
            type(self.max_inputs) is not int or self.max_inputs < 1
        ):
            raise ValueError("max_inputs must be positive or explicitly unbounded")
        bindings = tuple(
            r for r in self.registry.rules if r.predicate == self.predicate
        )
        if not bindings or len({r.direction for r in bindings}) != 1:
            raise ValueError(
                "input corrections require one native predicate orientation"
            )
        predicate, _ = self.registry.bindings()[self.predicate]
        roles = {role.name: role for role in self.registry.roles}
        parent, child = roles[predicate.source], roles[predicate.target]
        if bindings[0].direction == "child_to_parent":
            parent, child = child, parent
        object.__setattr__(self, "bindings", bindings)
        object.__setattr__(self, "input_role", parent)
        object.__setattr__(self, "consumer_role", child)
        registered = {
            (r.relationship_type, r.version, r.writer_contract) for r in bindings
        }
        for binding in bindings:
            # Historical labels remain readable. A new governed assertion always
            # uses the current writer without silently changing its lineage version.
            governed = is_strict_canonical_edge_type(binding.relationship_type)
            if binding.writer_contract is not None and not governed:
                raise ValueError("annotated input requires a supported governed writer")
            required = V0_CONTRACT if governed else None
            if (binding.relationship_type, binding.version, required) not in registered:
                raise ValueError("input rule lacks a matching current writer binding")


def _check_role(row: Instance, role: Role):
    if (row.category, row.type, row.subtype, row.version) not in role.coordinates:
        raise HistoryError(f"endpoint does not satisfy the {role.name} role")
    _reject_service_owned_mutation(row, "instance")


def _check_membership(session, old, consumer, replacement, rule):
    parent, child = aliased(Instance), aliased(Instance)
    tenants = frozenset({str(consumer.tenant_id)})
    selectors = [
        active_binding(
            Edge,
            parent,
            child,
            binding=binding,
            source_role=rule.input_role,
            target_role=rule.consumer_role,
            root=consumer,
            tenants=tenants,
        )
        for binding in rule.bindings
    ]
    current = (
        session.query(Edge)
        .join(parent, parent.uid == Edge.parent_instance_uid)
        .join(child, child.uid == Edge.child_instance_uid)
        .filter(Edge.child_instance_uid == consumer.uid, or_(*selectors))
        .order_by(Edge.uid)
        .with_for_update(of=Edge)
        .populate_existing()
        .all()
    )
    if old.uid not in {link.uid for link in current}:
        raise RevisionConflict("disputed assertion is outside the active input rule")
    if any(link.parent_instance_uid == replacement.uid for link in current):
        raise RevisionConflict("replacement is already a current input")
    if len({link.parent_instance_uid for link in current}) != len(current) or (
        rule.max_inputs is not None and len(current) > rule.max_inputs
    ):
        raise RevisionConflict("ambiguous input set or cardinality conflict")


def _locked_subjects(session, scope, request):
    """Use the same deterministic endpoint and lineage lock order as history."""
    owner = dict(
        tenant_id=UUID(scope["tenant"]),
        domain_code=scope["domain"],
        issuer_app_code=scope["owner"],
    )
    refs = (request.previous, request.replacement, request.consumer, *request.evidence)
    instances = session.query(Instance).filter_by(**owner)
    rows = {
        row.euid: row
        for row in instances.filter(Instance.euid.in_([ref.euid for ref in refs]))
    }
    old = (
        session.query(Edge)
        .filter_by(**owner, euid=request.assertion.euid)
        .one_or_none()
    )
    if old is None or any(ref.euid not in rows for ref in refs):
        raise LookupError("correction subject is unavailable")
    previous, replacement, consumer, *evidence = (rows[ref.euid] for ref in refs)
    if len({previous.uid, replacement.uid, consumer.uid}) != 3:
        raise HistoryError("expected two different inputs and a distinct consumer")
    if (old.parent_instance_uid, old.child_instance_uid) != (
        previous.uid,
        consumer.uid,
    ):
        raise RevisionConflict("disputed assertion endpoints differ")
    lock_records(session, [*rows.values(), old])
    return previous, replacement, consumer, old, evidence


def replace_input(
    session,
    request: Replacement,
    *,
    rule: InputRule,
    authorize: Callable[[Any, Replacement], bool],
    owner_validators: dict | None = None,
):
    """Caller owns the transaction and must authorize every subject, even on replay."""

    def require_access():
        if authorize(session, request) is not True:
            raise PermissionError("input correction is not authorized")

    if request.rule_version != rule.version:
        raise RevisionConflict("input rule version changed")
    history = HistoryService(session, owner_validators=owner_validators)
    scope = history._scope()
    if rule.owner != scope["owner"] or not scope["tenant"]:
        raise PermissionError("input rule requires its tenant-scoped owner")
    validator = history.owner_validators.get(rule.owner)
    if validator is None:
        raise PermissionError("a registered owner correction validator is required")
    body = request.model_dump()
    ctx = history._correction_attribution(body)
    plan = {
        **body,
        "format": "tapdb.input-replacement/v1",
        "scope": scope,
        "predicate": rule.predicate,
        "service_id": rule.registry.service_id,
        "input_role": rule.input_role.model_dump(),
        "consumer_role": rule.consumer_role.model_dump(),
        "bindings": [binding.model_dump() for binding in rule.bindings],
        "max_inputs": rule.max_inputs,
        "actor": [
            ctx["actor_kind"],
            ctx["actor_issuer"],
            ctx["actor_subject"],
            ctx["service_identity"],
        ],
    }
    digest = hashlib.sha256(_canonical(plan).encode()).hexdigest()
    try:
        key, replay = history._begin_correction(scope, plan, digest)
        if replay is None:
            previous, replacement, consumer, old, supporting = _locked_subjects(
                session, scope, request
            )
    except (HistoryError, LookupError, RevisionConflict):
        # A denied caller cannot distinguish an absent subject from a conflict.
        require_access()
        raise

    # Fresh requests authorize the locked rows. A replay authorizes access to
    # the original decision, without demanding that it is still the live input.
    require_access()
    if replay is not None:
        return replay

    subjects = (previous, replacement, consumer, old, *supporting)
    refs = (
        request.previous,
        request.replacement,
        request.consumer,
        request.assertion,
        *request.evidence,
    )
    for obj, ref in zip(subjects, refs, strict=True):
        require_revision(obj, ref.revision)
        if obj.is_deleted:
            raise RevisionConflict("a correction subject has been withdrawn")
    _check_role(previous, rule.input_role)
    _check_role(replacement, rule.input_role)
    _check_role(consumer, rule.consumer_role)
    _check_membership(session, old, consumer, replacement, rule)
    evidence = [
        {"euid": row.euid, "revision": row.record_revision} for row in supporting
    ]
    prior_metadata = v0_edge_metadata_from_lineage(old)
    metadata = None
    if is_strict_canonical_edge_type(old.relationship_type):
        metadata = {
            "asserted_by_system": rule.owner,
            "semantic_source": {"euid": replacement.euid, "role": rule.input_role.name},
            "semantic_target": {"euid": consumer.euid, "role": rule.consumer_role.name},
            "evidence_refs": evidence,
            "correlation_id": request.operation_id,
            "causation_id": old.euid,
        }
    with session.begin_nested():
        validator(session, old, {"is_deleted": True})
        apply_guarded_fields(
            session,
            old,
            {"is_deleted": True},
            expected_revision=request.assertion.revision,
        )
        new = _new_lineage(
            parent=replacement,
            child=consumer,
            relationship_type=old.relationship_type,
            coordinates=(old.category, old.type, old.subtype, old.version),
            v0_edge=metadata,
        )
        session.add(new)
        session.flush()
        validator(session, new, {"is_deleted": False})
        return history._save_receipt(
            scope,
            key,
            {
                "format": "tapdb.correction-receipt/v1",
                "plan_sha256": digest,
                "operation": "tapdb.input-replacement/v1",
                "operation_id": request.operation_id,
                "reason": request.reason,
                "rule_version": rule.version,
                "predicate": rule.predicate,
                "relationship": old.relationship_type,
                "lineage_version": old.version,
                "previous_contract": prior_metadata["contract"]
                if prior_metadata
                else None,
                "writer_contract": V0_CONTRACT if metadata else None,
                "withdrawn": old.euid,
                "asserted": new.euid,
                "revisions": {
                    old.euid: old.record_revision,
                    new.euid: new.record_revision,
                },
                "evidence_refs": evidence,
            },
        )
