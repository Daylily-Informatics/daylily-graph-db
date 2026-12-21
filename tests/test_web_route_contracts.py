"""HTTP contracts for independent and composed routers without a database."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from daylily_tapdb.revisions import RevisionConflict
from daylily_tapdb.web import ingestion, management, saved_queries, semantics

TENANT = "ae4a2294-21ca-4c58-9ed3-21b92ac964e5"
EUID = "M-AGX-ANG5"


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    def user():
        return {"username": "editor", "authentication_source": "tapdb", "euid": EUID}

    surface = management.build_management_surface(
        config_path=str(tmp_path_factory.mktemp("routes") / "config.yaml"),
        require_user=user,
        require_admin=user,
    )
    app = FastAPI()
    app.include_router(surface.router)
    with TestClient(app) as http:
        yield http


@pytest.fixture
def connection(monkeypatch):
    cfg = dict(
        tenant_id=TENANT, domain_code="M", owner_repo_name="catalog", client_id="web"
    )
    conn = SimpleNamespace(
        _bundle=SimpleNamespace(cfg=cfg),
        session_scope=Mock(return_value=nullcontext(object())),
    )
    for module in (management, saved_queries):
        monkeypatch.setattr(module, "get_db", lambda path: nullcontext(conn))
    return conn


@pytest.mark.parametrize(
    "tenant,message",
    [
        (TENANT.upper(), "canonical UUID"),
        (UUID(TENANT), "canonical UUID"),
        ("11111111-1111-4111-8111-111111111111", "outside"),
    ],
)
def test_saved_query_rejects_invalid_tenant_before_attribution(
    connection, tenant, message
):
    with pytest.raises(PermissionError, match=message):
        saved_queries.saved_query_principal({"tenant_id": tenant}, connection)
    assert not hasattr(connection, "attribution")


def test_saved_query_read_and_write_transactions(client, connection, monkeypatch):
    factory = Mock(spec=saved_queries.SavedQueryService)
    monkeypatch.setattr(saved_queries, "SavedQueryService", factory)
    service = factory.return_value
    service.list.return_value = [{"euid": EUID}]
    response = client.get("/api/saved-queries?limit=4&after_uid=7")
    assert response.status_code == 200
    assert response.json() == [{"euid": EUID}]
    service.list.assert_called_once_with("query", limit=4, after_uid=7)
    connection.session_scope.assert_called_once_with(
        commit=False, read_only=True, isolation_level="REPEATABLE READ"
    )
    principal = factory.call_args.kwargs["principal"]
    assert principal.tenant_id == UUID(TENANT)
    assert principal.actor_subject == connection.attribution.actor_subject == EUID
    assert not principal.is_admin

    service.create.return_value = {"revision": 1}
    body = {"name": "graph", "definition": {"nodes": []}}
    response = client.post("/api/dag-views", json=body)
    assert response.status_code == 201
    assert response.json() == {"revision": 1}
    service.create.assert_called_once_with("view", description="", **body)
    connection.session_scope.assert_called_with(
        commit=True, read_only=False, isolation_level="REPEATABLE READ"
    )


@pytest.mark.parametrize(
    "error,status",
    [
        (RevisionConflict, 409),
        (LookupError, 404),
        (PermissionError, 403),
        (ValueError, 422),
    ],
)
def test_saved_query_run_failure(client, connection, monkeypatch, error, status):
    service = Mock(spec=saved_queries.SavedQueryService)
    service.run.side_effect = error("query rejected")
    monkeypatch.setattr(saved_queries, "SavedQueryService", Mock(return_value=service))
    response = client.post(
        f"/api/saved-queries/{EUID}/run", json={"expected_revision": 3}
    )
    assert response.status_code == status
    assert response.json() == {"detail": "query rejected"}
    service.run.assert_called_once_with(EUID, expected_revision=3, parameters={})


@pytest.mark.parametrize(
    "route,change",
    [
        ("name", {"name": "revised"}),
        ("status", {"bstatus": "ready"}),
        ("edit-json", {"json_addl": {"color": "red"}}),
    ],
)
@pytest.mark.parametrize(
    "error,status",
    [
        (RevisionConflict, 409),
        (LookupError, 404),
        (PermissionError, 403),
        (ValueError, 400),
    ],
)
def test_object_edit_failure(
    client, connection, monkeypatch, route, change, error, status
):
    monkeypatch.setattr(
        management, "find_object_by_euid", lambda *_: (object(), "instance")
    )
    update = Mock(side_effect=error("edit rejected"))
    monkeypatch.setattr(management, "update_object", update)
    body = dict(change, apply=True, expected_revision=4)
    if route == "edit-json":
        body["reason"] = "correct color"
        if error is ValueError:
            status = 422
    response = client.post(f"/api/object/{EUID}/{route}", json=body)
    assert response.status_code == status
    assert response.json() == {"detail": "edit rejected"}
    assert update.call_args.args[1].euid == EUID
    assert update.call_args.args[2] == change
    assert update.call_args.kwargs == dict(
        actor="editor", dry_run=False, expected_revision=4
    )


@pytest.mark.parametrize(
    "change,detail",
    [
        ({"name": " padded "}, "name must be nonblank exact text"),
        ({"properties": []}, "properties must be a JSON object"),
        ({"create_children": 1}, "create_children must be an explicit boolean"),
    ],
)
def test_create_validation_before_db(client, connection, change, detail):
    body = dict(name="record", properties={}, create_children=False)
    response = client.post(f"/api/create/{EUID}", json=body | change)
    assert response.status_code == 422
    assert response.json() == {"detail": detail}
    connection.session_scope.assert_not_called()


@pytest.mark.parametrize(
    "error,status,detail",
    [
        (PermissionError, 403, "import is not permitted"),
        (LookupError, 404, "import resource is unavailable"),
        (RevisionConflict, 409, "rejected"),
        (ingestion.IngestionError, 422, "rejected"),
        (ValueError, 422, "invalid import definition or native constraint"),
    ],
)
def test_ingestion_apply_error_disclosure(error, status, detail):
    service = Mock(spec=ingestion.IngestionService)
    service.apply.side_effect = error("rejected")
    app = FastAPI()
    app.include_router(ingestion.ingestion_router(service_dependency=lambda: service))
    body = {"operation_id": "upload-7", "expected_revision": 1}
    with TestClient(app) as http:
        response = http.post(f"/api/ingestion/v1/adapters/{EUID}/apply", json=body)
    service.apply.assert_called_once_with(EUID, **body)
    assert response.status_code == status
    assert response.json() == {"detail": detail}


@pytest.mark.parametrize(
    "error,status,detail",
    [
        (LookupError, 404, "semantic_root_not_found"),
        (PermissionError, 403, "semantic_access_denied"),
        (ValueError, 422, "invalid_semantic_query"),
    ],
)
def test_semantic_error_disclosure(monkeypatch, error, status, detail):
    operation = Mock(side_effect=error("internal details"))
    monkeypatch.setattr(semantics, "related", operation)
    registry, session, visibility = object(), object(), object()
    scope = frozenset({TENANT})
    app = FastAPI()
    app.include_router(
        semantics.semantic_router(
            registry=registry,
            session_dependency=lambda: session,
            visibility_dependency=lambda: visibility,
            tenant_scope=scope,
        )
    )
    query = dict(
        root_euid=EUID,
        rule_version="1",
        predicate="contains",
        max_nodes=5,
        max_edges=4,
        max_depth=2,
        max_results=3,
    )
    with TestClient(app) as http:
        response = http.post("/api/semantics/v1/related", json=query)
    operation.assert_called_once_with(
        session,
        semantics.SemanticQuery(**query),
        registry=registry,
        tenant_scope=scope,
        visibility=visibility,
    )
    assert response.status_code == status
    assert response.json() == {"detail": detail}
