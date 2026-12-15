"""The service command dispatches published operations with host-owned identity."""

import json

import pytest
from typer.testing import CliRunner

from daylily_tapdb.cli import framework_app
from daylily_tapdb.cli.remote import ServiceEndpoint


@pytest.fixture
def service(tmp_path, monkeypatch):
    endpoint = tmp_path / "endpoint.json"
    endpoint.write_text(
        json.dumps(
            {
                "service_id": "example",
                "base_url": "https://example.test",
                "prefix": "/tapdb",
                "token_env": "TAPDB_SERVICE_EXAMPLE",
            }
        )
    )
    request = tmp_path / "request.json"
    request.write_text('{"expected_revision": 3}')
    calls = []

    def record(self, method, path, payload):
        calls.append((self.service_id, method, path, payload))
        return {"receipt": "host_result"}

    monkeypatch.setattr(ServiceEndpoint, "request", record)

    def invoke(command, *args):
        return CliRunner().invoke(
            framework_app,
            ["--json", "service", command, "--endpoint", str(endpoint), *args],
        )

    return invoke, request, endpoint, calls


@pytest.mark.parametrize(
    "command,arguments,method,route,write",
    [
        (
            "audit",
            "--cursor next",
            "GET",
            "audit?cursor=next&limit=50&euid=&changed_by=&operation_type=ALL",
            False,
        ),
        ("overview", "", "GET", "admin/overview", False),
        ("inventory", "", "GET", "admin/inventory", False),
        (
            "backup-receipt",
            "--receipt-id job",
            "GET",
            "admin/backups/receipts/job",
            False,
        ),
        ("templates", "--category box", "GET", "templates?category=box", False),
        (
            "template-seed",
            "--seed-euid key",
            "GET",
            "templates/seed?seed_euid=key",
            False,
        ),
        ("creation-template", "--euid key", "GET", "create/key", False),
        ("instantiate", "--euid key", "POST", "create/key", True),
        ("executors", "", "GET", "saved-query-executors", False),
        ("list", "--kind query", "GET", "saved-queries?limit=25&after_uid=0", False),
        (
            "list",
            "--kind view --after-uid 18 --limit 3",
            "GET",
            "dag-views?limit=3&after_uid=18",
            False,
        ),
        ("get", "--kind query --euid key", "GET", "saved-queries/key", False),
        (
            "revision",
            "--kind view --euid key --revision 3 --epoch a&b",
            "GET",
            "dag-views/key/revisions/3?epoch=a%26b",
            False,
        ),
        (
            "revision",
            "--kind query --euid key --revision 1",
            "GET",
            "saved-queries/key/revisions/1",
            False,
        ),
        ("run", "--kind query --euid key", "POST", "saved-queries/key/run", False),
        ("run", "--kind view --euid key", "POST", "dag-views/key/run", False),
        ("create", "--kind query", "POST", "saved-queries", True),
        ("edit", "--kind view --euid key", "PUT", "dag-views/key", True),
        ("delete", "--kind query --euid key", "DELETE", "saved-queries/key", True),
        ("variant", "--kind view --euid key", "POST", "dag-views/key/variants", True),
        ("bind", "--euid key", "PUT", "dag-views/key/query", True),
        ("template-validate", "", "POST", "templates/validate", False),
        ("template-create", "", "POST", "templates", True),
    ],
)
def test_service_dispatch(service, command, arguments, method, route, write):
    invoke, request, _, calls = service
    policy = framework_app.registry.get_command(("service", command)).policy
    assert policy.supports_json
    assert policy.mutates_state is write
    args = arguments.split()
    payload = None
    if method != "GET":
        args.extend(["--request", str(request)])
        payload = json.loads(request.read_text())
    if write:
        assert invoke(command, *args).exit_code != 0
        assert not calls
        args.append("--apply")
    result = invoke(command, *args)
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(result.stdout) == {"receipt": "host_result"}
    assert calls == [("example", method, "/api/" + route, payload)]


@pytest.mark.parametrize("bad_key", [".", "..", "a/b", "x?run", "%2F", "a#b"])
def test_service_member_requires_single_key(service, bad_key):
    invoke, _, _, calls = service
    assert invoke("get", "--kind", "query", "--euid", bad_key).exit_code != 0
    assert not calls


def test_malformed_documents_do_not_reach_service(service):
    invoke, request, endpoint, calls = service
    for invalid in ("{", "[]"):
        request.write_text(invalid)
        assert invoke("template-validate", "--request", str(request)).exit_code != 0
    endpoint.write_text('{"token":"private_value"}')
    failure = invoke("executors")
    assert failure.exit_code != 0
    assert "private_value" not in failure.output
    assert not calls
