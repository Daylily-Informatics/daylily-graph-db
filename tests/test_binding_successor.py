"""Binding recovery consumes the existing SQL result and cannot repeat a binding."""

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from daylily_tapdb.migration19.binding_recovery import BindingSuccessor
from daylily_tapdb.migration19.state import RecoveryError


@pytest.fixture
def pending_binding(tmp_path):
    family, op = str(uuid4()), str(uuid4())
    folder = tmp_path / op / "5"
    folder.mkdir(parents=True)
    selection = BindingSuccessor(
        format="tapdb-binding-successor/v1",
        family=family,
        operation=op,
        generation=13,
        attempt=5,
        original_release="20.0.2",
        successor_release="20.0.5",
        authorization="recorded owner approval",
    )
    member = {"database_oid": 421}
    issuer = {"version": 2}
    positions = {"retained": {"next_value": 17}}
    sql = {
        "status": "apply",
        "release": "20.0.2",
        "indexes": [],
        "migrations": ["managed"],
    }
    plan = {
        "family": family,
        "operation": op,
        "work": str(tmp_path),
        "generation": 0,
        "release": "20.0.2",
        "sql": sql,
        "mode": "internal",
        "euid_cutoff": "frozen_source",
        "previous_issuer": issuer,
        "target_issuer": issuer,
        "active_member": member,
        "destination": member,
        "preserved_reservations": positions,
    }
    common = {
        "member": member,
        "preserved_reservations": positions,
        "euid_next": {"retained": 17},
    }
    log = Mock(family=family)
    log.current.return_value = SimpleNamespace(
        active=op, generation=13, issuer=issuer, member=member
    )
    log.operation.return_value = {
        "request": plan,
        "status": "pending",
        "stage": "binding",
        "attempt": 5,
    }
    log.recovery.return_value = log.sql_recovery.return_value = (
        log.binding_recovery.return_value
    ) = None
    log.results.return_value = {
        "target_quarantine": {"member": member, "status": "quarantined"},
        "backup": {**common, "pg_dump": 0},
        "allocators": {**common, "release": "released"},
        "sql": {**sql, "status": "applied", "attempt": 4},
    }
    log.events.return_value = [
        {
            "stage": "binding",
            "phase": "intent",
            "generation": 12,
            "detail": {"attempt": 5},
        },
        {
            "stage": "binding",
            "phase": "interrupted",
            "generation": 13,
            "detail": {"attempt": 5, "reason": "InternalError"},
        },
    ]
    return selection, log, plan, folder


def test_binding_successor_requires_same_commits_and_attempt(pending_binding):
    selection, log, plan, _ = pending_binding
    assert (
        selection.review(log, plan, "20.0.5", 5)["committed"]
        == log.results.return_value
    )
    for key, value in (("authorization", ""), ("generation", 12), ("attempt", 6)):
        with pytest.raises(RecoveryError):
            selection.model_copy(update={key: value}).review(log, plan, "20.0.5", 5)
    with pytest.raises(RecoveryError):
        selection.review(log, plan, "20.0.4", 5)
    del log.results.return_value["sql"]
    with pytest.raises(RecoveryError):
        selection.review(log, plan, "20.0.5", 5)


@pytest.mark.parametrize("receipt", ["binding.json", "binding.result.json"])
def test_binding_successor_rejects_any_prior_plan_or_result(pending_binding, receipt):
    selection, log, plan, folder = pending_binding
    (folder / receipt).touch()
    with pytest.raises(RecoveryError, match="binding receipt"):
        selection.review(log, plan, "20.0.5", 5)
