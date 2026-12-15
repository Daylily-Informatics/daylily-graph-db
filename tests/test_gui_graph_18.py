"""Management graph and object contracts against a mounted, scoped PostgreSQL app."""

from tests.test_mounted_runtime_pg import _instantiate, _publish, _read
from tests.test_mounted_runtime_pg import mounted as mounted
from tests.test_runtime_principal_pg import principal_database as principal_database


def test_management_graph_revisions_mutations_and_relationship_pages(mounted):
    client = mounted.client
    api = "/tapdb/api"
    template = _publish(client)
    root, first, second = [_instantiate(client, template) for _ in range(3)]

    def snapshot(start):
        return _read(client, f"{api}/graph", start_euid=start)["elements"]

    visible = snapshot("")
    revisions = {
        item["data"]["euid"]: item["data"]["record_revision"]
        for item in visible["nodes"]
    }
    url = f"{api}/object/{root}"
    first_link = {
        "expected_revision": revisions[root],
        "related_expected_revision": revisions[first],
        "related_euid": first,
        "relationship_type": "related",
        "direction": "child",
    }
    client.cookies.set("session", "reader")
    assert client.post(f"{url}/lineage", json=first_link).status_code == 403
    client.cookies.set("session", "editor")
    for field in ("expected_revision", "related_expected_revision"):
        stale = {**first_link, field: first_link[field] + 1}
        assert client.post(f"{url}/lineage", json=stale).status_code == 409

    receipts = []
    for child in (first, second):
        payload = {
            **first_link,
            "related_euid": child,
            "related_expected_revision": revisions[child],
        }
        response = client.post(f"{url}/lineage", json=payload)
        assert response.status_code == 200, response.text
        receipts.append(response.json())

    combined = "/api/dag/combined/v1"
    capabilities = _read(client, combined + "/capabilities")
    assert capabilities["max_nodes"] == 20
    query = {"root_euid": root, "direction": "parent_to_child", "max_depth": 1}
    for option in (
        {"max_depth": 3},
        {"limit": 6},
        {"max_nodes": 21},
        {"cursor": "bad"},
    ):
        assert client.post(combined + "/search", json=query | option).status_code == 422
    response = client.post(combined + "/search", json=query)
    assert response.status_code == 200, response.text
    assert response.json()["page"]["limit"] == 5
    assert [row["euid"] for row in response.json()["items"]] == [first, second]
    embedded = client.post("/tapdb" + combined + "/search", json=query)
    assert embedded.status_code == 200, embedded.text
    assert [row["euid"] for row in embedded.json()["items"]] == [first, second]

    rooted = snapshot(root)
    assert {
        row["data"]["euid"]: row["data"]["record_revision"] for row in rooted["nodes"]
    } == {key: revisions[key] for key in (root, first, second)}
    assert {
        row["data"]["euid"]: row["data"]["record_revision"] for row in rooted["edges"]
    } == {row["lineage_euid"]: row["record_revision"] for row in receipts}

    page = _read(client, url, relationship_limit=1)
    assert [r["related_euid"] for r in page["relationships"]["parent_of"]] == [first]
    after = page["relationship_page"]["next_children_after"]
    assert after is not None
    page = _read(client, url, relationship_limit=1, children_after=after)
    assert [r["related_euid"] for r in page["relationships"]["parent_of"]] == [second]
    assert page["relationship_page"]["next_children_after"] is None
    back = _read(client, f"{api}/object/{first}")
    assert [r["related_euid"] for r in back["relationships"]["child_of"]] == [root]
    assert client.get(url, params={"relationship_limit": 101}).status_code == 422

    hit = _read(client, f"{api}/search", euid=root, tenant_id=mounted.tenant)
    assert [row["euid"] for row in hit["items"]] == [root]
    edge = receipts[0]
    delete_url = f"{api}/objects/{edge['lineage_euid']}"
    stale = {"apply": True, "expected_revision": edge["record_revision"] + 1}
    assert client.delete(delete_url, params=stale).status_code == 409
    params = {"apply": True, "expected_revision": edge["record_revision"]}
    deleted = client.delete(delete_url, params=params)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["dry_run"] is False
