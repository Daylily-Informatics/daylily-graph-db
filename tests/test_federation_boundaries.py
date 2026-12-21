"""Reverse reference client and mounted owner contracts, entirely in memory."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from daylily_tapdb.dag_contract import DagV2Limits, _manifest_for
from daylily_tapdb.federation import (
    DagServiceTarget,
    DagV2FederationClient,
    FederationContractError,
    FederationLimits,
    FederationOperationError,
)
from daylily_tapdb.services.federation_reverse import ReverseReferenceRequest
from daylily_tapdb.web import federation as web

OWNER = DagServiceTarget("alpha", "https://alpha.example")
MANIFEST = _manifest_for(
    service_id="alpha",
    display_name="Alpha",
    limits=DagV2Limits(max_depth=3, max_nodes=100, max_search_page_size=2),
)
PATH = "/api/dag/federation/v1/reverse"


@pytest.fixture
def query():
    return ReverseReferenceRequest(
        targets=[
            {
                "target_service_id": "beta",
                "target_object_euid": "M-A-BA",
                "target_euid_spec_version": "2.0.0",
            }
        ],
        relationship_type="references",
        assertion_authority="lab",
        limit=1,
    )


@pytest.fixture
def owner_page(query):
    return {
        "meta": {
            "contract": "dag:reverse:v1",
            "service_id": "alpha",
            "owner_revision": "a" * 64,
            "truncated": False,
            "truncation_reason": None,
        },
        "items": [
            {
                **query.targets[0].model_dump(),
                "source_service_id": "alpha",
                "source_euid": "M-A-CV",
                "source_euid_spec_version": "2.0.0",
                "lineage_euid": "M-A-DP",
                "lineage_euid_spec_version": "2.0.0",
                "external_reference_euid": "M-A-EJ",
                "external_reference_euid_spec_version": "2.0.0",
                "relationship_type": "references",
                "assertion_authority": "lab",
            }
        ],
        "page": {"limit": 1, "returned": 1, "next_cursor": None},
    }


@pytest.fixture
def client(owner_page):
    transport = SimpleNamespace(
        manifest=AsyncMock(return_value=MANIFEST.to_dict()),
        reverse_references=AsyncMock(return_value=owner_page),
        search=AsyncMock(),
        object=AsyncMock(),
        graph=AsyncMock(),
    )
    return DagV2FederationClient(
        [OWNER], transport, limits=FederationLimits(search_limit=3)
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "cursor, truncated", [(None, False), ("next", False), (None, True)]
)
async def test_reverse_receipt_tracks_owner_bounds(
    client, owner_page, query, cursor, truncated
):
    owner_page["page"]["next_cursor"] = cursor
    owner_page["meta"].update(
        truncated=truncated, truncation_reason="max_edges" if truncated else None
    )
    result = await client.reverse_references(service_id="alpha", request=query)
    client.transport.reverse_references.assert_awaited_once_with(
        OWNER, request=query.model_dump(mode="json")
    )
    client.transport.object.assert_not_awaited()
    assert result["items"] == owner_page["items"]
    assert result["receipts"][0]["owner_revision"] == "a" * 64
    assert result["receipts"][0]["item_count"] == 1
    coverage = result["coverage"]
    assert coverage["complete"] is (cursor is None and not truncated)
    assert coverage["pending_pages"] is (cursor is not None)
    assert coverage["truncated_reasons"] == (["max_edges"] if truncated else [])


@pytest.mark.anyio
@pytest.mark.parametrize(
    "section, field, value, reason",
    [
        ("meta", "owner_revision", "short", "owner revision"),
        ("meta", "service_id", "beta", "page"),
        ("page", "next_cursor", "previous", "page"),
        ("page", "returned", 0, "page"),
        ("item", "target_service_id", "gamma", "assertion"),
        ("item", "relationship_type", "other", "assertion"),
        ("item", "assertion_authority", "other", "assertion"),
    ],
)
async def test_reverse_rejects_unbound_results(
    client, owner_page, query, section, field, value, reason
):
    row = owner_page["items"][0] if section == "item" else owner_page[section]
    row[field] = value
    query.cursor = "previous"
    with pytest.raises(
        FederationContractError, match="invalid reverse reference evidence"
    ) as exc:
        await client.reverse_references(service_id="alpha", request=query)
    assert reason in str(exc.value.__cause__)


@pytest.mark.anyio
async def test_reverse_admission_precedes_lookup(client, query):
    with pytest.raises(ValueError, match="ReverseReferenceRequest"):
        await client.reverse_references(service_id="alpha", request={})
    query.limit = 4
    with pytest.raises(ValueError, match="federation limits"):
        await client.reverse_references(service_id="alpha", request=query)
    client.transport.manifest.assert_not_awaited()
    query.limit = 3
    with pytest.raises(FederationContractError, match="owner page limit"):
        await client.reverse_references(service_id="alpha", request=query)
    client.transport.reverse_references.assert_not_awaited()
    del client.transport.reverse_references
    with pytest.raises(FederationContractError, match="transport is required"):
        await client.reverse_references(service_id="alpha", request=query)


@pytest.mark.anyio
async def test_reverse_hides_remote_failure_details(client, query):
    client.transport.reverse_references.side_effect = PermissionError(
        "private endpoint"
    )
    with pytest.raises(
        FederationOperationError, match="^reverse lookup failed: restricted$"
    ):
        await client.reverse_references(service_id="alpha", request=query)


@pytest.fixture
def mounted(monkeypatch, owner_page):
    session = object()
    conn = Mock()
    conn.session_scope.return_value = nullcontext(session)
    db = Mock(return_value=nullcontext(conn))
    lookup = Mock(return_value=owner_page)
    monkeypatch.setattr(web.runtime, "get_db", db)
    monkeypatch.setattr(
        web, "get_db_config", lambda *, config_path: {"scope": ["tenant"]}
    )
    monkeypatch.setattr(
        web, "configured_graph_tenant_scope", lambda cfg: frozenset(cfg["scope"])
    )
    monkeypatch.setattr(web, "reverse_references", lookup)
    app = FastAPI()
    app.include_router(
        web.reverse_reference_router(
            config_path="owner.yaml",
            manifest=MANIFEST,
            auth_dependency=lambda: {"actor": "reader"},
            actor_from_auth=lambda auth: auth["actor"],
        )
    )
    with TestClient(app) as http:
        yield SimpleNamespace(
            http=http, db=db, conn=conn, session=session, lookup=lookup
        )


def test_reverse_route_uses_authenticated_snapshot(mounted, query, owner_page):
    response = mounted.http.post(PATH, json=query.model_dump())
    assert response.status_code == 200
    assert response.json() == owner_page
    mounted.db.assert_called_once_with("owner.yaml")
    assert mounted.conn.app_username == "reader"
    mounted.conn.session_scope.assert_called_once_with(
        isolation_level="REPEATABLE READ", read_only=True
    )
    mounted.lookup.assert_called_once_with(
        mounted.session,
        request=query,
        service_name="alpha",
        principal="reader",
        tenant_scope=frozenset({"tenant"}),
    )


def test_reverse_route_checks_limit_before_db(mounted, query):
    query.limit = 3
    response = mounted.http.post(PATH, json=query.model_dump())
    assert response.status_code == 422
    assert response.json() == {"detail": "limit_exceeds_service_limit"}
    mounted.db.assert_not_called()


@pytest.mark.parametrize(
    "error, status, detail",
    [
        (web.StaleTraversalError, 409, "stale_traversal"),
        (ValueError, 422, "invalid_reverse_request"),
    ],
)
def test_reverse_route_maps_owner_errors(mounted, query, error, status, detail):
    mounted.lookup.side_effect = error("internal details")
    response = mounted.http.post(PATH, json=query.model_dump())
    assert response.status_code == status
    assert response.json() == {"detail": detail}
