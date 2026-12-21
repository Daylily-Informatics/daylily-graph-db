"""All writes go through the target's runtime, issuance and history contracts."""

import json
from pathlib import Path
from time import perf_counter_ns
from uuid import uuid4

from daylily_tapdb.factory import BatchInstance, BatchLink
from daylily_tapdb.history import HistoryService
from daylily_tapdb.models.lineage import generic_instance_lineage
from daylily_tapdb.security_context import (
    Attribution, reset_invocation_attribution, set_invocation_attribution,
)
from daylily_tapdb.sequences import validate_allocator_prefix

from .cases import TYPES, Bound, Fixture, Identity, code


def templates(directory: Path, prefix: str) -> None:
    prefix = validate_allocator_prefix(prefix)
    data = directory / "data"
    data.mkdir(parents=True, exist_ok=True)
    records = [
        dict(
            name=f"Evaluation {role}",
            polymorphic_discriminator="generic_template",
            category="data", type="evaluation", subtype=role, version="1.0",
            instance_prefix=prefix, is_singleton=False, bstatus="active",
            json_addl={"properties": {}, "instantiation_layouts": []},
        ) for role in TYPES
    ]
    with (data / "evaluation.json").open("x", encoding="utf-8") as file:
        json.dump({"templates": records}, file, indent=2)


def populate(rt, db, f: Fixture) -> Bound:
    instances = [
        BatchInstance(code(role), f"{role} {i}", tenant_id=rt.tenant)
        for i, role in enumerate(f.roles)
    ]
    with rt.actor("evaluation-create"), db.session_scope(commit=True) as session:
        nodes, edges = rt.factory().create_batch(
            session, instances, [BatchLink(*edge) for edge in f.edges],
        )
        return Bound(f, [Identity(n.euid, n.record_revision) for n in nodes],
                     [Identity(e.euid, e.record_revision) for e in edges])


def withdraw(rt, db, bound: Bound, ordinal: int) -> tuple[float, int]:
    """Plan outside the measured apply interval and return commit acknowledgment."""
    first = bound.fixture.cases[0]
    index = {1: first.first_input, 2: first.second_input}[ordinal]
    target = bound.edges[index].euid
    operation = str(uuid4())
    reason = "Withdraw one evaluation analysis input"

    def validate(session, record, fields):
        if (
            not isinstance(record, generic_instance_lineage)
            or record.euid != target
            or record.tenant_id != rt.tenant
            or record.relationship_type != "used"
            or fields != {"is_deleted": True}
        ):
            raise ValueError("Correction outside this evaluation case")

    def history(session):
        return HistoryService(session, owner_validators={rt.owner: validate})

    token = set_invocation_attribution(Attribution(
        actor_kind="service", actor_issuer=rt.owner, actor_subject=rt.name,
        service_identity=rt.client_id, request_id=str(uuid4()),
        operation_id=operation, correction_reason=reason,
    ))
    try:
        with db.session_scope(read_snapshot=True) as session:
            plan = history(session).plan_correction(
                [{"euid": target, "record_type": "lineage", "fields": {"is_deleted": True}}],
                operation_id=operation, reason=reason,
            )
        start = perf_counter_ns()
        with db.session_scope(commit=True) as session:
            history(session).apply_correction(plan)
        acknowledged = perf_counter_ns()
        return (acknowledged - start) / 1e6, acknowledged
    finally:
        reset_invocation_attribution(token)
