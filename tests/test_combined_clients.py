"""Exercise the HTTP and CLI boundaries with local fixtures only."""

import asyncio
import io
import json

import pytest
from typer.testing import CliRunner

from daylily_tapdb.cli import framework_app, remote
from daylily_tapdb.federation import DagServiceTarget, StaleContinuationError
from tests.test_combined_federation import _Owners, _query
from tests.test_federation_v10 import _persisted_euids as _persisted_euids


def endpoint(name="alpha"):
    return remote.ServiceEndpoint(
        service_id=name,
        base_url=f"https://{name}.test",
        token_env=f"TAPDB_SERVICE_{name.upper()}",
        prefix="/tapdb",
    )


def test_authenticated_requests_reject_redirects_and_close(monkeypatch):
    service = endpoint()
    calls = []
    response = io.BytesIO(b'{"ok":true}')
    response.status = 200

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("alpha.test", None)

        def request(self, *args, **kwargs):
            calls.append((args, kwargs))

        def getresponse(self):
            return response

        def close(self):
            calls.append("closed")

    monkeypatch.setattr(remote, "HTTPSConnection", Connection)
    monkeypatch.delenv(service.token_env, raising=False)
    with pytest.raises(ValueError, match="Missing"):
        service.request("GET", "/api/dag/manifest")
    monkeypatch.setenv(service.token_env, "fixture")
    assert service.request("POST", "/api/dag/combined/v1/search", {"limit": 2}) == {
        "ok": True
    }
    assert calls[0][0] == ("POST", "/tapdb/api/dag/combined/v1/search")
    assert json.loads(calls[0][1]["body"]) == {"limit": 2}
    assert calls[0][1]["headers"]["Authorization"] == "Bearer fixture"
    response.status = 302
    with pytest.raises(RuntimeError, match="302"):
        service.request("GET", "/api/dag/manifest")
    assert calls[2][1]["body"] is None
    assert calls.count("closed") == 2
    for status, error in (
        (403, PermissionError),
        (404, FileNotFoundError),
        (409, StaleContinuationError),
    ):
        response.status = status
        with pytest.raises(error):
            service.request("POST", "/api/dag/combined/v1/search", {"limit": 2})


@pytest.mark.anyio
async def test_exact_routes_and_origins(monkeypatch):
    service = endpoint()
    target = service.target()
    transport = remote.FleetTransport([service])
    monkeypatch.setattr(
        remote.ServiceEndpoint, "request", lambda self, method, path, body: path
    )
    assert (
        await transport.search(target, params={"q": "a+b"})
        == "/api/dag/v2/search?q=a%2Bb"
    )
    assert await transport.object(target, euid="root") == "/api/dag/v2/object/root"
    assert (
        await transport.reverse_references(target, request={})
        == "/api/dag/federation/v1/reverse"
    )
    assert (
        await transport.graph(target, euid="root", depth=1, max_nodes=5)
        == "/api/dag/v2/data?start_euid=root&depth=1&max_nodes=5&include_revisions=true"
    )
    with pytest.raises(ValueError, match="origin"):
        await transport.manifest(DagServiceTarget("alpha", "https://other.test"))


def test_federated_cli_consumes_owner_pages(monkeypatch, tmp_path):
    owners = _Owners()

    def call(self, method, path, body):
        if path == "/api/dag/manifest":
            return owners.manifests[self.service_id]
        if path == "/api/dag/combined/v1/capabilities":
            return owners.caps[self.service_id]
        assert method == "POST" and path == "/api/dag/combined/v1/search"
        return asyncio.run(owners.combined_search(self.target(), request=body))

    monkeypatch.setattr(remote.ServiceEndpoint, "request", call)
    fleet, request = tmp_path / "fleet.json", tmp_path / "query.json"
    fleet.write_text(
        json.dumps([endpoint(name).model_dump() for name in owners.manifests])
    )
    request.write_text(_query().model_dump_json())
    result = CliRunner().invoke(
        framework_app,
        [
            "--json",
            "objects",
            "federated-search",
            "--fleet",
            str(fleet),
            "--request",
            str(request),
            "--service-id",
            "alpha",
        ],
    )
    assert result.exit_code == 0, (result.stdout, result.exception)
    receipt = json.loads(result.stdout)
    assert receipt["returned"] == 4 and not receipt["meta"]["partial"]
    assert receipt["coverage"]["complete"]
    assert len(receipt["coverage"]["owner_revisions"]) == 2
    assert receipt["items"][-1]["global_id"] == "beta::three"
