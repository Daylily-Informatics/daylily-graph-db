"""Mounted management contracts using service-issued objects and receipts."""

import asyncio
import html
from urllib.parse import parse_qs, urlsplit

import pytest

from admin import backups
from daylily_tapdb.backup.receipts import (
    OPERATION_CREATE,
    STATUS_FAILED,
    SURFACE_API,
    Actor,
    receipts_dir,
    write_receipt,
)
from tests.test_mounted_runtime_pg import _instantiate, _publish, _read
from tests.test_mounted_runtime_pg import mounted as mounted
from tests.test_runtime_principal_pg import principal_database as principal_database


def test_template_read_apis_and_audit_continuation(mounted):
    client = mounted.client
    api = "/tapdb/api"
    template = _publish(client)
    catalog = _read(client, f"{api}/templates", category="container")
    assert any(row["euid"] == template for row in catalog["items"])
    seed = _read(client, f"{api}/templates/seed", seed_euid=template)
    assert seed["seed_template"]["euid"] == template
    assert seed["payload"]["templates"][0]["name"] == "Carrier"
    context = _read(client, f"{api}/create/{template}")
    assert context["template"]["euid"] == template
    assert context["template_code"] == "container/rack/carrier/1.0/"
    for path in (
        "templates",
        f"templates/new?seed_euid={template}",
        f"create/{template}",
    ):
        page = client.get(f"/tapdb/{path}")
        assert page.status_code == 200, page.text
        assert "Carrier" in page.text

    instance = _instantiate(client, template)
    params = {"operation_type": "INSERT", "limit": 1}
    first = _read(client, f"{api}/audit", **params)
    assert first["items"][0]["euid"] == instance
    cursor = first["page"]["next_cursor"]
    assert cursor
    response = client.get("/tapdb/audit", params=params)
    link = html.unescape(
        response.text.split('href="/tapdb/audit?', 1)[1].split('"', 1)[0]
    )
    assert parse_qs(urlsplit("?" + link).query)["cursor"] == [cursor]
    second = _read(client, f"{api}/audit", **params, cursor=cursor)
    assert second["items"][0]["euid"] == template
    assert second["items"][0]["audit_uid"] != first["items"][0]["audit_uid"]
    changed = {**params, "cursor": cursor, "operation_type": "DELETE"}
    assert client.get(f"{api}/audit", params=changed).status_code == 422
    assert client.get(f"{api}/audit", params={"cursor": "[]"}).status_code == 422

    client.cookies.set("session", "reader")
    assert client.get(f"{api}/templates").status_code == 200
    assert client.get(f"{api}/templates/seed").status_code == 403
    assert client.get(f"{api}/create/{template}").status_code == 403
    assert (
        client.get(f"{api}/audit", params={**params, "cursor": cursor}).status_code
        == 422
    )
    scoped = _read(client, f"{api}/audit", changed_by="editor", euid=instance)
    assert not scoped["can_query_any_actor"]
    assert scoped["warning"] and not scoped["items"]
    assert _read(client, f"{api}/object/{instance}")["audit_rows"] == []


def test_backup_worker_and_persisted_receipt(mounted, tmp_path, monkeypatch):
    client = mounted.client
    api = "/tapdb/api/admin/backups"
    monkeypatch.setattr(
        "daylily_tapdb.cli.db_config.get_backup_settings",
        lambda **kwargs: {"config_dir": str(tmp_path)},
    )
    original = backups.create_payload

    def create(*args, **kwargs):
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        return original(*args, **kwargs)

    monkeypatch.setattr(backups, "create_payload", create)
    invalid = client.post(api, json={"backup_class": "invalid"})
    assert invalid.status_code == 400
    assert invalid.json()["detail"]["error"] == "invalid_backup_class"

    receipt = write_receipt(
        receipts_dir(tmp_path),
        operation=OPERATION_CREATE,
        status=STATUS_FAILED,
        actor=Actor(surface=SURFACE_API, username="editor"),
        detail={"error": "Fixture failure"},
    )
    url = f"{api}/receipts/{receipt.receipt_id}"
    assert _read(client, url) == receipt.to_payload()
    page = client.get(f"/tapdb/admin/backups/receipts/{receipt.receipt_id}")
    assert "Fixture failure" in page.text
    client.cookies.set("session", "reader")
    assert client.get(url).status_code == 403
