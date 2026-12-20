"""Identity and error contracts at the GUI integrity transaction boundary."""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from daylily_tapdb.web import integrity
from daylily_tapdb.revisions import RevisionConflict


@pytest.fixture
def api(monkeypatch):
    cfg = {
        "database": "fixture",
        "schema_name": "isolated",
        "domain_code": "Z",
        "owner_repo_name": "fixture-owner",
        "client_id": "operator-console",
    }
    events = []
    admin = {
        "username": "operator",
        "role": "admin",
        "authentication_source": "host",
        "actor_kind": "service",
        "actor_subject": "caller",
        "actor_issuer": "trusted-host",
        "uid": 90,
    }
    reader = {"username": "viewer", "role": "user", "uid": 21}
    validators = {"owner": object()}
    session = object()

    @contextmanager
    def scope(*, commit):
        events.append((conn.app_username, commit, conn.attribution))
        yield session

    conn = SimpleNamespace(_bundle=SimpleNamespace(cfg=cfg), session_scope=scope)

    @contextmanager
    def acquire(path):
        assert path == "/test/explicit-target.yaml"
        conn.attribution = None
        yield conn

    def execute(received, operation, payload, *, owner_validators):
        assert received is session
        assert owner_validators is validators
        return {"operation": operation, "payload": payload}

    monkeypatch.setattr(integrity, "get_db", acquire)
    monkeypatch.setattr(integrity, "execute_integrity_operation", execute)
    app = FastAPI()
    app.include_router(
        integrity.integrity_router(
            config_path="/test/explicit-target.yaml",
            require_user=lambda: reader,
            require_admin=lambda: admin,
            owner_validators=validators,
        )
    )
    with TestClient(app) as client:
        yield client, events, admin, reader


def test_audit_filter_is_pinned_to_authenticated_actor(api):
    client, events, _, reader = api
    supplied = {"actor_issuer": "other", "actor_subject": "7", "limit": 1}
    response = client.post("/api/integrity/read/audit", json=supplied)
    assert response.status_code == 200
    assert response.json()["payload"] == {
        "actor_issuer": "tapdb:fixture:isolated:Z:fixture-owner",
        "actor_subject": "21",
        "limit": 1,
    }
    reader["role"] = "admin"
    response = client.post("/api/integrity/read/audit", json=supplied)
    assert response.json()["payload"] == supplied
    assert events == [("viewer", False, None), ("viewer", False, None)]


def test_write_uses_host_identity_and_carries_correction_intent(api):
    client, events, _, _ = api
    request = {"operation_id": "correct-label", "reason": "Verified source correction"}
    response = client.post("/api/integrity/write/apply-correction", json=request)
    assert response.status_code == 200
    ((username, commit, actor),) = events
    assert (username, commit) == ("operator", True)
    assert (actor.actor_issuer, actor.actor_subject) == ("trusted-host", "caller")
    assert actor.correction_reason == request["reason"]
    assert actor.service_identity == "operator-console"
    assert actor.operation_id == request["operation_id"]


@pytest.mark.parametrize(
    "identity",
    [
        {"uid": True},
        {"uid": 0},
        {"uid": "21"},
        {"uid": 21, "actor_issuer": "partial"},
        {"uid": 21, "actor_subject": "partial"},
        {"uid": 21, "authentication_source": "host"},
    ],
)
def test_identity_errors_precede_database_work_even_with_a_display_name(api, identity):
    client, events, admin, _ = api
    admin.clear()
    admin.update(username="operator", role="admin", **identity)
    response = client.post("/api/integrity/write/register", json={})
    assert response.status_code == 422
    assert not events


def test_malformed_operation_id_cannot_be_replaced_by_a_generated_id(api):
    client, events, *_ = api
    response = client.post("/api/integrity/write/register", json={"operation_id": ""})
    assert response.status_code == 422
    assert "operation_id" in response.json()["detail"]
    assert not events


def test_read_and_write_operations_are_disjoint(api):
    client, events, *_ = api
    for route in ("write/audit", "read/apply-correction"):
        assert client.post(f"/api/integrity/{route}", json={}).status_code == 404
    assert not events


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (RevisionConflict("stale proposal"), 409),
        (LookupError("missing object"), 404),
        (PermissionError("different tenant"), 403),
        (KeyError("target_type"), 422),
        (ValueError("invalid payload"), 422),
    ],
)
def test_native_failure_is_translated_to_the_matching_response(
    api, monkeypatch, error, status
):
    client, events, *_ = api

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(integrity, "execute_integrity_operation", fail)
    response = client.post("/api/integrity/write/register", json={})
    assert response.status_code == status
    assert response.json()["detail"] == str(error)
    assert len(events) == 1
