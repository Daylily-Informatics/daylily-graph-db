"""Object commands use the same governed writes and read scope as the API."""

import json

import pytest
from typer.testing import CliRunner

from daylily_tapdb.cli import framework_app as app
from tests.test_integrity_v11 import connection, context, create
from tests.test_integrity_v11 import db as db


def test_link_graph_combined_and_read_snapshot(db, tmp_path):
    actor = context("reader")
    with connection(db, actor) as conn:
        with conn.session_scope(commit=True) as session:
            first = create(session, "origin")
            second = create(session, "destination")
            key, child = first.euid, second.euid
            revisions = (first.record_revision, second.record_revision)
        with pytest.raises(ValueError, match="read_snapshot"):
            with conn.session_scope(commit=True, read_snapshot=True):
                pytest.fail("write transaction must not begin")
        with conn.session_scope(read_snapshot=True) as session:
            from sqlalchemy import text

            assert session.scalar(text("show transaction_read_only")) == "on"
            assert (
                session.scalar(text("show transaction_isolation")) == "repeatable read"
            )
    attr = tmp_path / "actor.json"
    attr.write_text(actor.to_json())
    runner = CliRunner()

    def invoke(command, *args):
        return runner.invoke(
            app,
            [
                "--config",
                str(db["config_path"]),
                "--json",
                "--attribution",
                str(attr),
                "objects",
                command,
                "--actor",
                "operator",
                *args,
            ],
        )

    params = [
        "--euid",
        key,
        "--related-euid",
        child,
        "--direction",
        "child",
        "--relationship-type",
        "derived_from",
        "--expected-revision",
        str(revisions[0]),
        "--related-expected-revision",
        str(revisions[1]),
    ]
    assert invoke("link", *params).exit_code != 0
    created = invoke("link", *params, "--apply")
    assert created.exit_code == 0, (created.output, created.exception)
    result = invoke("graph", "--start-euid", key)
    assert result.exit_code == 0, (result.output, result.exception)
    assert {
        n["data"]["euid"] for n in json.loads(result.stdout)["elements"]["nodes"]
    } == {key, child}
    query = tmp_path / "request.json"
    query.write_text(
        json.dumps(dict(root_euid=key, direction="parent_to_child", max_depth=1))
    )
    result = invoke("combined-search", "--request", str(query))
    assert result.exit_code == 0, (result.output, result.exception)
    assert [row["euid"] for row in json.loads(result.stdout)["items"]] == [child]


@pytest.mark.parametrize(
    "change",
    [{"depth": True}, {"max_nodes": 0}, {"max_edges": 5001}, {"start_euid": None}],
)
def test_graph_invalid_bounds_do_not_start_a_read(change):
    from daylily_tapdb.services.gui_graph import read_graph

    params = dict(
        service_id="catalog",
        start_euid="",
        depth=1,
        max_nodes=1,
        max_edges=1,
        tenant_scope=None,
    )
    with pytest.raises(ValueError):
        read_graph(None, **(params | change))


@pytest.mark.parametrize(
    "change",
    [{"relationship_limit": 0}, {"parents_after": -1}, {"children_after": True}],
)
def test_relationship_page_needs_valid_cursors(change):
    from daylily_tapdb.services.gui_lineage import object_relationships

    params = dict(relationship_limit=25, parents_after=0, children_after=0)
    with pytest.raises(ValueError):
        object_relationships(None, None, "instance", **(params | change))


@pytest.mark.parametrize(
    "change", [{"direction": "sideways"}, {"relationship_type": " "}, {"v0_edge": []}]
)
def test_invalid_relationship_is_refused_before_resolving_instances(change):
    from daylily_tapdb.services.gui_lineage import LineageInputError, add_object_lineage

    params = dict(
        direction="child",
        relationship_type="derived_from",
        expected_revision=1,
        related_expected_revision=1,
        euid="",
        related_euid="",
    )
    with pytest.raises(LineageInputError):
        add_object_lineage(None, **(params | change))
