"""Combined search against the isolated, scoped runtime fixture."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import aliased

from daylily_tapdb.external_references import (
    ExternalIdentifierTarget,
    ExternalLinkSpec,
    ExternalReferenceService,
    TapDBObjectTarget,
)
from daylily_tapdb.factory import InstanceFactory
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.revisions import apply_guarded_fields
from daylily_tapdb.services.combined_search import (
    CombinedSearchRequest,
    PropertyFilter,
    StaleTraversalError,
    search_combined,
)
from daylily_tapdb.services.federation_reverse import (
    ReverseReferenceRequest,
    reverse_references,
)
from daylily_tapdb.templates.manager import TemplateManager
from tests.test_integrity_v11 import connection, create
from tests.test_integrity_v11 import db as db


@pytest.mark.parametrize(
    "key",
    [
        "auth",
        "AUTH_mode",
        "client_url",
        "object_detail_path_template",
        "external_payload",
        "graph_presentation",
        "graph_data_path",
        "password_hash",
        "target_object_euid",
        "$.owner",
        "a.b",
        "tags[0]",
        "x' OR TRUE",
    ],
)
def test_private_fields_paths_and_sql_are_not_keys(key):
    with pytest.raises(ValidationError):
        PropertyFilter(key=key, op="exists")


@pytest.mark.parametrize(
    "arguments",
    [
        {"op": "unknown"},
        {"op": "missing", "value": None},
        {"op": "is_null", "value": False},
        {"op": "eq"},
        {"op": "eq", "value": None},
        {"op": "eq", "value": "x\x00y"},
        {"op": "gt", "value": True},
        {"op": "gte", "value": "12"},
        {"op": "lt", "value": float("nan")},
        {"op": "text", "value": ""},
        {"op": "text", "value": 4},
        {"op": "contains", "value": "item"},
        {"op": "contains", "value": [{"access_token": True}]},
        {"op": "exists", "path": "private"},
    ],
)
def test_reject_untyped_and_private_operands(arguments):
    with pytest.raises(ValidationError):
        PropertyFilter(key="stage", **arguments)


def _search(session, root, *, scope=None, **kwargs):
    payload = dict(root_euid=root, direction="parent_to_child", max_depth=3)
    request = CombinedSearchRequest.model_validate({**payload, **kwargs})
    return search_combined(
        session, request=request, service_name="catalog", tenant_scope=scope
    )


def _euids(result):
    return [item["euid"] for item in result["items"]]


@pytest.fixture
def graph(db):
    factory = InstanceFactory(TemplateManager(), domain_code="Z")
    with connection(db) as conn, conn.session_scope() as session:

        def new(name, **properties):
            return factory.create_instance(
                session,
                template_code="message/webhook/event/1.0/",
                name=name,
                properties=properties,
            )

        root = new("root", score=8)
        left = new("left", score="9")
        right = new("right", score=False)
        one = new(
            "one",
            score=8,
            stage=None,
            tags=["green", "blue"],
            note="Sample 100%_A",
            details={"count": 3, "flag": False},
        )
        two = new("two", score=12, stage="null", note="Sample 100XA")
        other = new("other", score=1)
        retired = new("retired")
        detached = new("detached")
        for parent, child in (
            (root, left),
            (root, right),
            (left, one),
            (right, one),
            (right, two),
            (two, root),
            (root, retired),
        ):
            factory.link_instances(session, parent, child, "derived_from")
        factory.link_instances(session, root, other, "contains")
        link = factory.link_instances(session, root, detached, "derived_from")
        link.is_deleted = True
        retired.is_deleted = True
        session.flush()
        yield (
            session,
            {
                obj.name: obj.euid
                for obj in (root, left, right, one, two, other, retired, detached)
            },
        )


def test_direction_cycle_convergence_and_page_binding(graph):
    session, keys = graph
    root = keys["root"]
    query = dict(
        relationship_types=["derived_from"],
        filters=[dict(key="score", op="gte", value=8)],
        limit=1,
    )
    first = _search(session, root, **query)
    assert _euids(first) == [keys["one"]]
    assert first["items"][0]["depth"] == 2
    assert "json_addl" not in first["items"][0]
    assert not first["traversal"]["truncated"]
    cursor = first["page"]["next_cursor"]
    second = _search(session, root, cursor=cursor, **query)
    assert _euids(second) == [keys["two"]]
    assert second["page"]["next_cursor"] is None
    with pytest.raises(ValueError, match="cursor"):
        _search(session, root, cursor=cursor, direction="both", **query)
    with pytest.raises(ValueError, match="cursor"):
        _search(session, root, cursor="invalid")
    assert _euids(_search(session, root, direction="child_to_parent", max_depth=1)) == [
        keys["two"]
    ]
    both = _search(session, root, direction="both")
    assert _euids(both) == [keys[k] for k in ("left", "right", "one", "two", "other")]
    assert [r["depth"] for r in both["items"]] == [1, 1, 2, 1, 1]
    with pytest.raises(LookupError):
        _search(session, keys["retired"])
    with pytest.raises(LookupError):
        _search(session, root, scope=frozenset({str(uuid4())}))


def test_limits_and_missing_matches_are_independent_of_paging(graph):
    session, keys = graph
    root = keys["root"]
    for setting in ("max_depth", "max_nodes", "max_edges"):
        result = _search(session, root, category="unmatched", **{setting: 1})
        assert result["items"] == []
        assert result["traversal"]["reason"] == setting
        assert result["page"]["next_cursor"] is None
    exact = _search(session, root, relationship_types=["contains"], max_edges=1)
    assert _euids(exact) == [keys["other"]]
    assert not exact["traversal"]["truncated"]
    for bad in (
        {"limit": 0},
        {"direction": "any"},
        {"max_depth": True},
        {"max_nodes": 1001},
        {"max_edges": 5001},
        {"tenant_id": str(uuid4())},
        {"relationship_types": ["x", "x"]},
        {"relationship_types": ["x "]},
    ):
        with pytest.raises(ValidationError):
            _search(session, root, **bad)


def test_typed_predicates_and_composition(graph):
    session, keys = graph
    root = keys["root"]

    def match(key, op, **operand):
        return _euids(_search(session, root, filters=[dict(key=key, op=op, **operand)]))

    assert match("stage", "exists") == [keys["one"], keys["two"]]
    assert match("stage", "is_null") == [keys["one"]]
    assert match("stage", "missing") == [keys[k] for k in ("left", "right", "other")]
    assert match("score", "eq", value=False) == [keys["right"]]
    assert match("score", "eq", value="9") == [keys["left"]]
    assert match("score", "gt", value=8) == [keys["two"]]
    assert match("score", "lt", value=8) == [keys["other"]]
    assert match("score", "lte", value=8) == [keys["one"], keys["other"]]
    assert match("note", "text", value="100%_a") == [keys["one"]]
    assert match("tags", "contains", value=["green"]) == [keys["one"]]
    assert match("details", "contains", value={"flag": False}) == [keys["one"]]
    endpoint = aliased(generic_instance)
    query = CombinedSearchRequest(
        root_euid=root,
        direction="both",
        max_depth=2,
        category="message",
        filters=[
            PropertyFilter(key="score", op="gt", value=7),
            PropertyFilter(key="score", op="lt", value=11),
        ],
    )
    assert session.scalars(
        select(endpoint.euid)
        .where(endpoint.euid.in_(keys.values()), query.endpoint_predicate(endpoint))
        .order_by(endpoint.uid)
    ).all() == [root, keys["one"]]


def test_reference_is_a_local_terminal_even_when_shared(db):
    with connection(db) as conn, conn.session_scope() as session:
        service = ExternalReferenceService(session)
        spec = ExternalLinkSpec(
            ExternalIdentifierTarget(
                namespace="qualification",
                kind="event",
                value=str(uuid4()),
                scope="public_global",
            ),
            "contains",
            "tapdb-test",
            datetime.now(UTC),
            "fixture",
        )
        root = create(session, "root")
        other = create(session, "other")
        for source in (root, other):
            session.refresh(source)
            outcome = service.attach(
                source, spec, expected_source_revision=source.record_revision
            )
        result = _search(session, root.euid, direction="both")
        assert _euids(result) == [outcome.reference.euid]
        assert result["traversal"]["reference_boundaries"] == 1
        assert _search(session, outcome.reference.euid, direction="both")["items"] == []


def test_nested_value_filter(graph):
    session, keys = graph
    args = {"key": "details", "path": ["count"], "op": "gte", "value": 3}
    hits = _search(
        session, keys["root"], direction="parent_to_child", max_depth=2, filters=[args]
    )
    assert _euids(hits) == [keys["one"]]
    with pytest.raises(ValidationError):
        PropertyFilter(**(args | {"path": ["credential"]}))


def test_change_to_an_intermediate_node_invalidates_page(graph):
    session, keys = graph
    query = dict(limit=1, filters=[dict(key="score", op="gte", value=8)])
    page = _search(session, keys["root"], **query)
    cursor = page["page"]["next_cursor"]
    assert cursor is not None
    intermediate = session.scalar(
        select(generic_instance).where(generic_instance.euid == keys["left"])
    )
    apply_guarded_fields(
        session,
        intermediate,
        {"name": "updated intermediate"},
        expected_revision=intermediate.record_revision,
    )
    with pytest.raises(StaleTraversalError):
        _search(session, keys["root"], cursor=cursor, **query)


def test_reverse_batch_is_exact_scoped_and_revision_bound(
    db, current_reference_targets
):
    with connection(db) as conn, conn.session_scope() as session:
        service = ExternalReferenceService(session)
        local = create(session, "source")
        targets = []
        for owner, issued in zip(
            ("beta", "gamma"), current_reference_targets, strict=True
        ):
            target = dict(
                target_service_id=owner,
                target_object_euid=issued,
                target_euid_spec_version="2.0.0",
            )
            targets.append(target)
            session.refresh(local)
            service.attach(
                local,
                ExternalLinkSpec(
                    TapDBObjectTarget(**target),
                    "references",
                    "tapdb-test",
                    datetime.now(UTC),
                    "α" * 2048,
                ),
                expected_source_revision=local.record_revision,
            )

        def read(actor="reader", scope=None, **changes):
            request = ReverseReferenceRequest(targets=targets, limit=1, **changes)
            return reverse_references(
                session,
                request=request,
                service_name="alpha",
                principal=actor,
                tenant_scope=scope,
            )

        first = read()
        cursor = first["page"]["next_cursor"]
        second = read(cursor=cursor)
        assert second["page"]["next_cursor"] is None
        assert first["meta"]["owner_revision"] == second["meta"]["owner_revision"]
        rows = first["items"] + second["items"]
        assert [row["target_service_id"] for row in rows] == ["beta", "gamma"]
        assert all(row["source_euid"] == local.euid for row in rows)
        assert all(row["assertion_provenance"] == "α" * 2048 for row in rows)
        assert not read(assertion_authority="other")["items"]
        assert not read(scope=frozenset({str(uuid4())}))["items"]
        assert read(max_edges=1)["meta"]["truncated"]
        with pytest.raises(ValueError, match="cursor"):
            read(actor="different", cursor=cursor)
        session.refresh(local)
        apply_guarded_fields(
            session, local, {"name": "changed"}, expected_revision=local.record_revision
        )
        with pytest.raises(StaleTraversalError):
            read(cursor=cursor)
