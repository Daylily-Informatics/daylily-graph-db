"""Exercise input correction policy and the HTTP boundary without a database."""

from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from daylily_tapdb.factory import TemplateVersionError
from daylily_tapdb.semantics import NativeRule, Predicate, Role, SemanticRegistry
from daylily_tapdb.services import assertion_corrections as service
from daylily_tapdb.web.corrections import CorrectionContext, corrections_router


@pytest.fixture
def rule():
    registry = SemanticRegistry(
        service_id="catalog",
        version="1",
        roles=(
            Role(name="input", templates=("set/generic/generic/1.0/",)),
            Role(name="consumer", templates=("message/webhook/event/1.0/",)),
        ),
        predicates=(Predicate(name="feeds", source="input", target="consumer"),),
        rules=(
            NativeRule(
                predicate="feeds",
                relationship_type="consumed_input",
                direction="parent_to_child",
                version="1.0.0",
            ),
        ),
    )
    return service.InputRule("daylily-tapdb", registry, "feeds", 1)


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"owner": " padded"}, "exact owner"),
        ({"max_inputs": True}, "max_inputs"),
        ({"max_inputs": 0}, "max_inputs"),
        ({"predicate": "unknown"}, "orientation"),
    ],
)
def test_invalid_rule_configuration(rule, changes, message):
    with pytest.raises(ValueError, match=message):
        replace(rule, **changes)


def test_forward_roles_and_unsupported_writer(rule):
    assert rule.input_role.name == "input"
    assert rule.consumer_role.name == "consumer"
    binding = rule.bindings[0].model_copy(update={"writer_contract": "historical"})
    registry = rule.registry.model_copy(update={"rules": (binding,)})
    with pytest.raises(ValueError, match="supported governed writer"):
        replace(rule, registry=registry)


@pytest.fixture
def body():
    return {
        "operation_id": "correct-selection",
        "reason": "Owner corrected the input",
        "rule_version": "1",
        "assertion": {"euid": "M-EDG-A9KV", "revision": 2},
        "previous": {"euid": "M-AGX-ANG5", "revision": 1},
        "replacement": {"euid": "M-AGX-ANG6", "revision": 1},
        "consumer": {"euid": "M-AGX-ANG7", "revision": 1},
        "evidence": [{"euid": "M-AGX-ANG8", "revision": 1}],
    }


@pytest.fixture
def history(monkeypatch, rule):
    history = Mock()
    history._scope.return_value = {"owner": rule.owner, "tenant": "tenant"}
    history.owner_validators = {rule.owner: Mock()}
    history._correction_attribution.return_value = {
        "actor_kind": "user",
        "actor_issuer": "catalog",
        "actor_subject": "reviewer",
        "service_identity": "catalog",
    }
    history._begin_correction.return_value = ("key", {"withdrawn": "M-EDG-A9KV"})
    monkeypatch.setattr(service, "HistoryService", Mock(return_value=history))
    return history


@pytest.fixture
def endpoint(rule):
    session = Mock()
    context = CorrectionContext(
        rule=rule,
        session_for=Mock(return_value=nullcontext(session)),
        authorize=Mock(return_value=True),
    )
    app = FastAPI()
    app.include_router(corrections_router(context_dependency=lambda: context))
    with TestClient(app) as client:

        def post(body):
            return client.post("/api/corrections/v1/replace-input", json=body)

        yield post, context, session


def test_duplicate_evidence_is_rejected_before_session(endpoint, body):
    post, context, _ = endpoint
    body["evidence"] *= 2
    response = post(body)
    assert response.status_code == 422
    assert "duplicate supporting evidence" in response.text
    context.session_for.assert_not_called()


def test_replay_is_authorized_in_attributed_session(endpoint, body, history):
    post, context, session = endpoint
    response = post(body)
    assert response.status_code == 200
    assert response.json() == {"withdrawn": body["assertion"]["euid"]}
    context.session_for.assert_called_once_with(body["operation_id"], body["reason"])
    context.authorize.assert_called_once_with(session, service.Replacement(**body))
    session.query.assert_not_called()


@pytest.mark.parametrize(
    "allowed, status, detail",
    [
        (False, 403, "correction is not permitted"),
        (True, 404, "correction subject unavailable"),
    ],
)
def test_only_authorized_callers_see_missing_subject(
    endpoint, body, history, allowed, status, detail
):
    post, context, _ = endpoint
    context.authorize.return_value = allowed
    history._begin_correction.side_effect = LookupError("private subject details")
    response = post(body)
    assert response.status_code == status
    assert response.json() == {"detail": detail}
    context.authorize.assert_called_once()


@pytest.mark.parametrize("missing", ["tenant", "owner", "validator"])
def test_incomplete_owner_scope_denied_before_planning(
    endpoint, body, history, missing
):
    post, _, _ = endpoint
    if missing == "validator":
        history.owner_validators.clear()
    else:
        history._scope.return_value[missing] = None
    assert post(body).status_code == 403
    history._begin_correction.assert_not_called()


def test_stale_rule_is_distinct_from_template_conflict(endpoint, body, history):
    post, _, _ = endpoint
    response = post({**body, "rule_version": "obsolete"})
    assert response.status_code == 409
    assert response.json() == {"detail": "input rule version changed"}
    assert "X-TapDB-Error" not in response.headers
    history._scope.assert_not_called()

    history._begin_correction.side_effect = TemplateVersionError("retired template")
    response = post(body)
    assert response.status_code == 409
    assert response.headers["X-TapDB-Error"] == "template_version"
    assert response.json() == {"detail": "retired template"}


def test_invalid_correction_surfaces_validation_reason(endpoint, body, history):
    post, _, _ = endpoint
    history._begin_correction.side_effect = service.HistoryError("invalid attribution")
    response = post(body)
    assert response.status_code == 422
    assert response.json() == {"detail": "invalid attribution"}


@pytest.mark.parametrize(
    "case, error, message",
    [
        ("missing_evidence", LookupError, "subject is unavailable"),
        ("same_input", service.HistoryError, "two different inputs"),
        ("changed_endpoint", service.RevisionConflict, "endpoints differ"),
    ],
)
def test_invalid_subjects_fail_before_locking(body, monkeypatch, case, error, message):
    if case == "same_input":
        body["replacement"] = body["previous"]
    request = service.Replacement(**body)
    rows = [
        SimpleNamespace(uid=uid, euid=ref.euid)
        for uid, ref in enumerate(
            [
                request.previous,
                request.replacement,
                request.consumer,
                *request.evidence,
            ],
            start=1,
        )
    ]
    if case == "missing_evidence":
        rows.pop()
    old = SimpleNamespace(
        parent_instance_uid=2 if case == "changed_endpoint" else 1,
        child_instance_uid=3,
    )
    session = Mock()
    scoped = session.query.return_value.filter_by.return_value
    scoped.filter.return_value = rows
    scoped.one_or_none.return_value = old
    lock = Mock()
    monkeypatch.setattr(service, "lock_records", lock)
    scope = {
        "tenant": "12345678-1234-4321-8765-123456789012",
        "domain": "catalog",
        "owner": "daylily-tapdb",
    }
    with pytest.raises(error, match=message):
        service._locked_subjects(session, scope, request)
    lock.assert_not_called()


@pytest.mark.parametrize(
    "withdrawn, status, detail",
    [
        (True, 409, "a correction subject has been withdrawn"),
        (False, 422, "endpoint does not satisfy the input role"),
    ],
)
def test_locked_subject_policy_precedes_writes(
    endpoint, body, history, monkeypatch, withdrawn, status, detail
):
    post, _, session = endpoint
    history._begin_correction.return_value = ("key", None)
    previous = SimpleNamespace(
        record_revision=1,
        is_deleted=False,
        category="message",
        type="webhook",
        subtype="event",
        version="1.0",
    )
    replacement = SimpleNamespace(record_revision=1, is_deleted=False)
    consumer = SimpleNamespace(record_revision=1, is_deleted=False)
    old = SimpleNamespace(record_revision=2, is_deleted=False)
    evidence = SimpleNamespace(record_revision=1, is_deleted=withdrawn)
    monkeypatch.setattr(
        service,
        "_locked_subjects",
        Mock(return_value=(previous, replacement, consumer, old, [evidence])),
    )
    response = post(body)
    assert response.status_code == status
    assert response.json() == {"detail": detail}
    session.begin_nested.assert_not_called()
    history._save_receipt.assert_not_called()


@pytest.mark.parametrize(
    "other_parent, message",
    [
        (2, "replacement is already a current input"),
        (1, "ambiguous input set"),
        (4, "cardinality conflict"),
    ],
)
def test_conflicting_current_inputs(rule, other_parent, message):
    old = SimpleNamespace(uid=11, parent_instance_uid=1)
    other = SimpleNamespace(uid=12, parent_instance_uid=other_parent)
    consumer = SimpleNamespace(
        uid=3,
        tenant_id="12345678-1234-4321-8765-123456789012",
        domain_code="catalog",
        issuer_app_code=rule.owner,
    )
    replacement = SimpleNamespace(uid=2)
    session = Mock()
    query = session.query.return_value
    for method in (
        "join",
        "filter",
        "order_by",
        "with_for_update",
        "populate_existing",
    ):
        getattr(query, method).return_value = query
    query.all.return_value = [old, other]
    with pytest.raises(service.RevisionConflict, match=message):
        service._check_membership(session, old, consumer, replacement, rule)
