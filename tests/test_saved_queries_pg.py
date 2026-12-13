"""Tenant-scoped definition, graph and search behavior on native storage."""

from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import BaseModel, ValidationError

from daylily_tapdb.revisions import RevisionConflict
from daylily_tapdb.services.graph_payloads import (
    GraphLineageReader,
    build_graph_v2_payload,
)
from daylily_tapdb.services.object_lookup import find_object_by_euid
from daylily_tapdb.services.object_search import search_objects
from daylily_tapdb.services.saved_queries import (
    ObjectSearchParameters,
    QueryExecutor,
    SavedQueryPrincipal,
    SavedQueryService,
    ViewDefinition,
    is_saved_definition,
    query_executors,
)
from daylily_tapdb.templates.loader import (
    find_tapdb_core_config_dir,
    load_template_configs,
)
from tests.test_integration import (
    _drop_schema,
    _install_bound_schema,
    _runtime_connection,
    _seed_identity_prefixes,
    _seed_templates,
)


@pytest.fixture
def definitions(pytestconfig, attributed_write):
    tenant = uuid4()
    schema = f"tapdb_definitions_{uuid4().hex[:12]}"
    operator, dsn, config = _install_bound_schema(
        pytestconfig,
        schema,
        Path(__file__).resolve().parents[1] / "schema" / "tapdb_schema.sql",
        domain_code="T",
        tenant_id=tenant,
    )
    options = dict(
        schema_name=schema,
        config_identity=config,
        tenant_id=tenant,
        allow_global_rows=True,
    )
    try:
        with (
            _runtime_connection(
                dsn=operator, connection_role="operator", **options
            ) as conn,
            conn.session_scope(commit=True) as session,
        ):
            _seed_identity_prefixes(session, "GSE")
            templates = [
                t
                for t in load_template_configs(find_tapdb_core_config_dir())
                if t["category"] in {"query", "view"}
            ]
            _seed_templates(session, templates)
        with (
            _runtime_connection(dsn=dsn, **options) as conn,
            conn.session_scope(commit=False) as session,
        ):
            yield SavedQueryService(
                session,
                domain_code="T",
                owner_repo_name="daylily-tapdb",
                principal=SavedQueryPrincipal(tenant, "test-host", "author"),
            )
    finally:
        _drop_schema(operator, schema, runtime_dsns=(dsn,))


def _query():
    return {
        "contract": "tapdb.saved-query-definition/v1",
        "executor": "tapdb.object-search/v1",
        "specification": {"category": "query"},
    }


def _view():
    return {
        "contract": "tapdb.dag-view-definition/v2",
        "layout": "labware",
        "arrow_direction": "child_to_parent",
        "content_mode": "parallel",
        "time_order": "older_left",
        "group_offsets": [],
        "node_offsets": [],
        "lanes": [],
        "visibility": {
            "historical_placements": True,
            "empty_positions": False,
            "hidden_nodes": [],
            "hidden_edges": [],
            "hidden_relationship_types": ["archived"],
        },
        "viewport": {"mode": "fit"},
        "replay": {"rate": 1.0, "fit_on_step": True},
        "labels": ["euid", "name"],
    }


def test_binding_and_variants_preserve_native_lineage_and_revisions(definitions):
    service = definitions
    assert service.list("query")["items"] == []
    query = service.create("query", name="Queries", description="", definition=_query())
    key, rev = query["euid"], query["record_revision"]
    owner = "daylily-tapdb"
    selector = {
        "euid": key,
        "service_id": owner,
        "euid_spec_version": query["euid_spec_version"],
    }
    layout = _view()
    layout["node_offsets"] = [{"node": selector, "delta": {"x": 2, "y": 4}}]
    original = _view()
    original["visibility"]["hidden_nodes"] = [{"service_id": owner, "euid": key}]
    with pytest.raises(ValidationError, match="euid_spec_version"):
        service.create("view", name="Undeclared", description="", definition=original)
    historical = service._definition("view", original, stored=True)
    assert historical["visibility"]["hidden_nodes"][0] == selector
    assert "euid_spec_version" not in original["visibility"]["hidden_nodes"][0]
    view = service.create("view", name="Layout", description="test", definition=layout)
    vid = view["euid"]
    with pytest.raises(ValueError, match="no query"):
        service.run_view(
            vid,
            expected_revision=view["record_revision"],
            expected_query_revision=rev,
            parameters={},
        )
    with pytest.raises(ValueError, match="requires a query"):
        service.bind_query(
            vid, expected_revision=view["record_revision"], expected_query_revision=rev
        )
    linked = service.bind_query(
        vid,
        expected_revision=view["record_revision"],
        query_euid=key,
        expected_query_revision=rev,
    )
    assert linked["record_revision"] == view["record_revision"] + 1
    (link,) = linked["relationships"]
    assert (link["parent_euid"], link["child_euid"]) == (key, vid)
    assert link["parent_euid_spec_version"] == query["euid_spec_version"]
    assert (
        service.bind_query(
            vid,
            expected_revision=linked["record_revision"],
            query_euid=key,
            expected_query_revision=rev,
        )
        == linked
    )
    result = service.run_view(
        vid,
        expected_revision=linked["record_revision"],
        expected_query_revision=rev,
        parameters={"limit": 1},
    )
    assert result["query"]["result"]["items"][0]["euid"] == key
    assert result["query"]["query_euid_spec_version"] == query["euid_spec_version"]
    copy = service.variant(
        "view",
        vid,
        expected_revision=linked["record_revision"],
        name="Copy",
        description="",
    )
    assert {edge["parent_euid"] for edge in copy["relationships"]} == {vid, key}
    fork = service.variant(
        "query", key, expected_revision=rev, name="Fork", description=""
    )
    assert fork["relationships"][0]["parent_euid"] == key
    page = service.list("view", limit=1)
    assert page["items"] == [linked]
    assert service.list("view", after_uid=page["page"]["next_after_uid"])["items"] == [
        copy
    ]
    unbound = service.bind_query(vid, expected_revision=linked["record_revision"])
    assert unbound["relationships"] == []
    changed = service.update(
        "query",
        key,
        expected_revision=rev,
        name="Edited",
        description="revised",
        definition=_query(),
    )
    assert changed["name"] == "Edited"
    assert service.revision("query", key, revision=rev)["state"]["name"] == "Queries"
    with pytest.raises(RevisionConflict):
        service.run(key, expected_revision=rev, parameters={})
    assert service.delete("query", key, expected_revision=changed["record_revision"])[
        "is_deleted"
    ]
    with pytest.raises(LookupError):
        service.get("query", key)


def test_graph_and_search_reuse_only_the_scoped_projection(definitions):
    service = definitions
    original = service.create(
        "query", name="First", description="", definition=_query()
    )
    key, rev = original["euid"], original["record_revision"]
    other = SavedQueryService(
        service.session,
        domain_code="T",
        owner_repo_name=service.owner,
        principal=SavedQueryPrincipal(
            service.principal.tenant_id, "test-host", "reader"
        ),
    )
    assert not other.get("query", key)["can_edit"]
    with pytest.raises(PermissionError):
        other.delete("query", key, expected_revision=rev)
    variants = [
        other.variant(
            "query", key, expected_revision=rev, name=f"Copy {i}", description=""
        )
        for i in range(4)
    ]
    session = service.session
    session.expire_all()
    root, kind = find_object_by_euid(session, key)
    assert kind == "instance" and is_saved_definition(root)
    reader = GraphLineageReader(session)
    reader.batch_size = 2
    result = build_graph_v2_payload(
        root,
        record_type=kind,
        service_id=service.owner,
        depth=1,
        max_nodes=4,
        lineage_reader=reader,
    )
    assert len(result["elements"]["nodes"]) == 4
    assert len(result["elements"]["edges"]) == 3
    assert "max_nodes" in result["meta"]["truncation_reason"]
    results = search_objects(
        session,
        record_type="instance",
        service_name=service.owner,
        name_like="Copy",
        limit=2,
    )
    next_page = search_objects(
        session,
        record_type="instance",
        service_name=service.owner,
        name_like="Copy",
        limit=2,
        cursor=results["page"]["next_cursor"],
    )
    assert [row["euid"] for row in results["items"] + next_page["items"]] == [
        row["euid"] for row in variants
    ]
    assert next_page["page"]["next_cursor"] is None
    scoped = dict(
        service_name=service.owner, tenant_id=str(service.principal.tenant_id)
    )
    matched = search_objects(
        session,
        **scoped,
        record_type="instance",
        q="copy",
        category="query",
        type_name="saved",
        subtype="generic",
        euid_like=variants[1]["euid"],
    )
    assert [row["euid"] for row in matched["items"]] == [variants[1]["euid"]]
    edges = search_objects(
        session,
        **scoped,
        q="VaRiAnT",
        relationship_type="saved_query_variant_of",
        limit=2,
    )
    assert len(edges["items"]) == 2 and all(
        row["record_type"] == "lineage" for row in edges["items"]
    )
    others = search_objects(
        session,
        **scoped,
        q="VaRiAnT",
        relationship_type="saved_query_variant_of",
        cursor=edges["page"]["next_cursor"],
    )
    assert len(others["items"]) == 2 and not others["page"]["next_cursor"]
    with pytest.raises(ValueError, match="record_type"):
        search_objects(session, **scoped, record_type="untyped")
    with pytest.raises(ValueError, match="cursor"):
        search_objects(session, **scoped, cursor="broken")
    with pytest.raises(ValueError, match="limit"):
        search_objects(session, **scoped, limit=True)
    assert (
        search_objects(session, service_name=service.owner, euid=key)["page"][
            "returned"
        ]
        == 1
    )
    assert (
        search_objects(session, service_name=service.owner, euid=key.lower())["items"]
        == []
    )
    with pytest.raises(ValueError):
        search_objects(session, service_name=service.owner, euid=" " + key)
    with pytest.raises(ValueError, match="cursor"):
        search_objects(
            session,
            record_type="lineage",
            service_name=service.owner,
            cursor=results["page"]["next_cursor"],
        )


def test_object_search_preserves_native_field_and_pattern_matching(definitions):
    service = definitions
    keys = [
        service.create("query", name=name, description="", definition=_query())["euid"]
        for name in ("TaRgEt-focus 100%_done", r"École \ target-focus", "ends-at-field")
    ]

    def search(term, **options):
        return search_objects(
            service.session,
            service_name=service.owner,
            tenant_id=str(service.principal.tenant_id),
            record_type="instance",
            q=term,
            **options,
        )

    page = search("target-fOCUS", limit=1)
    assert [row["euid"] for row in page["items"]] == keys[:1]
    second = search("target-fOCUS", limit=1, cursor=page["page"]["next_cursor"])
    assert [row["euid"] for row in second["items"]] == keys[1:2]
    assert second["page"]["next_cursor"] is None
    for term, matches in (
        ("qUeRy", keys),
        ("TaR%ocus", keys[:2]),
        ("100__done", keys[:1]),
        (r"100\%\_done", keys[:1]),
        (r"\\ target", keys[1:2]),
        ("ÉCOLE", keys[1:2]),
        ("ends-at-fieldquery", []),
        ("ends-at-field%query", []),
        ("ends-at-field\x1fquery", []),
    ):
        assert [row["euid"] for row in search(term)["items"]] == matches, term


def test_authoring_rejects_ambiguous_untrusted_or_invalid_inputs(definitions):
    service = definitions
    for invalid in [
        dict(_query(), executor="unregistered"),
        dict(_query(), specification={"sql": "invalid"}),
        dict(_query(), specification={"secret": "invalid"}),
        dict(_query(), specification={"q": {"url": "invalid"}}),
    ]:
        with pytest.raises(ValueError):
            service.create("query", name="Bad", description="", definition=invalid)
    with pytest.raises(ValueError):
        service.create("view", name="Bad", description="", definition={})
    for bad in ({"limit": 0}, {"after_uid": -1}, {"limit": True}):
        with pytest.raises(ValueError):
            service.list("query", **bad)
    with pytest.raises(ValueError):
        service.list("invalid")
    with pytest.raises(ValueError, match="description"):
        service.create("query", name="Bad", description=1, definition=_query())
    with pytest.raises(ValueError):
        service.create("query", name=" bad", description="", definition=_query())
    with pytest.raises(TypeError):
        SavedQueryService(
            service.session,
            domain_code="T",
            owner_repo_name=service.owner,
            principal=None,
        )
    assert service.list("query")["items"] == []


def test_definition_schema_and_extensions_reject_unsafe_shapes():
    with pytest.raises(ValueError):
        SavedQueryPrincipal(None, "test", "user")
    with pytest.raises(ValueError):
        SavedQueryPrincipal(uuid4(), "test", "user", 1)
    executor = query_executors()["tapdb.object-search/v1"]
    assert query_executors({"service.local": executor})["service.local"] is executor
    for bad in (
        {"tapdb.object-search/v1": executor},
        {"service.local": None},
        {"not\nvalid": executor},
        {"bad": QueryExecutor(object, object, lambda: None)},
        {"bad": QueryExecutor(BaseModel, BaseModel, lambda: None)},
        {"bad": QueryExecutor(ObjectSearchParameters, ObjectSearchParameters, None)},
    ):
        with pytest.raises((TypeError, ValueError)):
            query_executors(bad)
    lane = {"lane_id": "visible", "visible": True, "delta": {"x": 0, "y": 0}}
    with pytest.raises(ValidationError, match="lanes"):
        ViewDefinition.model_validate(dict(_view(), lanes=[lane, lane]))
