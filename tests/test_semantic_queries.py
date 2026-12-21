"""Contracts for service-owned local explanations, using native fixture identities."""

from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import true

from daylily_tapdb.external_references import (
    OPAQUE_IDENTIFIER_TEMPLATE_CODE,
    ExternalIdentifierTarget,
    ExternalLinkSpec,
    ExternalReferenceService,
)
from daylily_tapdb.factory import InstanceFactory
from daylily_tapdb.history import HistoryService
from daylily_tapdb.semantics import (
    ExplainQuery,
    NativeRule,
    Predicate,
    Role,
    SemanticIncompleteError,
    SemanticQuery,
    SemanticRegistry,
    SemanticVisibility,
    describe,
    explain,
    related,
)
from daylily_tapdb.templates.manager import TemplateManager
from tests.test_integrity_v11 import connection, context, create
from tests.test_integrity_v11 import db as db

_EVENT = "message/webhook/event/1.0/"
_SET = "set/generic/generic/1.0/"


def _predicate(name, source="record", target="record", **kwargs):
    return Predicate(name=name, source=source, target=target, **kwargs)


def _rule(predicate, label, direction="parent_to_child", version="1.0.0", **kwargs):
    return NativeRule(
        predicate=predicate,
        relationship_type=label,
        version=version,
        direction=direction,
        **kwargs,
    )


def _registry(**changes):
    definition = dict(
        service_id="catalog",
        version="1",
        roles=(
            Role(name="record", templates=(_EVENT,)),
            Role(name="run", templates=(_SET,)),
            Role(name="location", templates=(OPAQUE_IDENTIFIER_TEMPLATE_CODE,)),
        ),
        predicates=(
            _predicate("prepared", broader=("source",), inverse="prepared_into"),
            _predicate("source", broader=("ancestor",)),
            _predicate("ancestor", transitive=True, inverse="descendant"),
            _predicate("member", target="run", inverse="has_member"),
            _predicate(
                "represented", source="run", paths=(("has_member", "ancestor"),)
            ),
            _predicate("placed"),
            _predicate("collected"),
            _predicate("origin", paths=(("placed", "collected"),)),
            _predicate("evidence"),
            _predicate("producer"),
            _predicate("stored", target="location"),
        ),
        rules=(
            _rule("prepared", "prepared_into", "child_to_parent"),
            _rule("source", "input_to", "child_to_parent"),
            _rule("member", "member_of"),
            _rule("placed", "placed"),
            _rule("collected", "collected_from"),
            _rule("evidence", "documented_by"),
            _rule("producer", "produced_by"),
            _rule("stored", "stored_at", version="1.0"),
        ),
    )
    return SemanticRegistry(**(definition | changes))


def _request(root, predicate, **changes):
    values = dict(
        root_euid=root,
        predicate=predicate,
        rule_version="1",
        max_nodes=100,
        max_edges=100,
        max_depth=8,
        max_results=50,
    )
    return values | changes


def _read(session, root, predicate, *, policy=None, scope=None, **changes):
    return related(
        session,
        SemanticQuery(**_request(root, predicate, **changes)),
        registry=_registry(),
        tenant_scope=scope,
        visibility=SemanticVisibility.rls_only() if policy is None else policy,
    )


def _ids(result):
    return [item["euid"] for item in result["items"]]


def test_versioned_bindings_reject_ambiguity_cycles_and_untyped_paths():
    registry = _registry()
    assert describe(registry)["version"] == "1"
    with pytest.raises(ValidationError, match="duplicate"):
        _registry(roles=registry.roles * 2)
    with pytest.raises(ValidationError, match="ambiguous"):
        _registry(rules=registry.rules + (_rule("producer", "input_to"),))
    with pytest.raises(ValidationError, match="ambiguous inverse"):
        _registry(predicates=registry.predicates + (_predicate("has_member"),))
    with pytest.raises(ValidationError, match="cyclic"):
        _registry(
            predicates=registry.predicates
            + (
                _predicate("cycle", paths=(("other", "placed"),)),
                _predicate("other", broader=("cycle",), paths=(("cycle", "source"),)),
            )
        )
    with pytest.raises(ValidationError, match="endpoint roles"):
        _registry(
            predicates=registry.predicates
            + (_predicate("bad", paths=(("member", "source"),)),)
        )
    with pytest.raises(ValidationError, match="terminal"):
        _registry(
            predicates=registry.predicates + (_predicate("leave", source="location"),)
        )
    with pytest.raises(ValidationError):
        Role(name="record", templates=("message/webhook/event/*/",))


def test_input_corrections_require_a_current_writer_at_the_registered_version():
    from daylily_tapdb.graph_contracts.v0 import V0_CONTRACT
    from daylily_tapdb.services.assertion_corrections import InputRule

    def install(*rules):
        registry = _registry(
            predicates=(_predicate("input", source="run", target="record"),),
            rules=rules,
        )
        return InputRule(
            owner="daylily-tapdb",
            registry=registry,
            predicate="input",
            max_inputs=1,
        )

    def binding(version, contract):
        return _rule(
            "input",
            "RUN_CONSUMED",
            "child_to_parent",
            version=version,
            writer_contract=contract,
        )

    historical = binding("1.0", "earlier_catalog_writer")
    with pytest.raises(ValueError, match="current writer"):
        install(historical, binding("1.0.0", V0_CONTRACT))
    rule = install(historical, binding("1.0", V0_CONTRACT))
    assert rule.input_role.name == "record"
    assert rule.consumer_role.name == "run"
    assert rule.bindings[0] == historical


@pytest.fixture
def graph(db):
    # Use the isolated fixture's existing templates. Exact native relationships
    # distinguish roles and the set template distinguishes the run.
    names = (
        "source",
        "other",
        "left",
        "right",
        "library",
        "peer",
        "receipt",
        "holder",
        "origin",
        "registration",
        "second_registration",
    )
    factory = InstanceFactory(TemplateManager(), domain_code="Z")
    with connection(db) as conn, conn.session_scope(commit=True) as session:
        nodes = {name: create(session, name) for name in names}
        nodes["run"] = factory.create_instance(session, template_code=_SET, name="run")
        edges = {}
        for parent, child, label in (
            ("source", "left", "input_to"),
            ("source", "right", "input_to"),
            ("left", "library", "prepared_into"),
            ("right", "library", "prepared_into"),
            ("other", "peer", "prepared_into"),
            ("library", "run", "member_of"),
            ("peer", "run", "member_of"),
            ("library", "receipt", "documented_by"),
            ("holder", "library", "placed"),
            ("registration", "library", "produced_by"),
            ("second_registration", "peer", "produced_by"),
            ("library", "peer", "member_of"),  # Wrong target kind.
        ):
            edge = factory.link_instances(session, nodes[parent], nodes[child], label)
            edges[parent, child] = edge.euid
        target = ExternalIdentifierTarget(
            namespace="catalog",
            kind="location",
            value=str(uuid4()),
            scope="public_global",
        )
        service = ExternalReferenceService(session)
        for name in ("registration", "second_registration"):
            obj = nodes[name]
            session.refresh(obj)
            link = service.attach(
                obj,
                ExternalLinkSpec(
                    target, "stored_at", "catalog", datetime.now(UTC), "inventory"
                ),
                expected_source_revision=obj.record_revision,
            )
        nodes["location"] = link.reference
        return {name: obj.euid for name, obj in nodes.items()}, edges


def test_direction_broadening_and_participation_do_not_invent_origin(db, graph):
    ids, edges = graph
    with connection(db) as conn, conn.session_scope(read_snapshot=True) as session:
        direct = _read(session, ids["library"], "prepared")["items"]
        assert all(item["kind"] == "direct" for item in direct)
        assert [item["euid"] for item in direct] == [ids["left"], ids["right"]]
        assert _ids(_read(session, ids["left"], "prepared_into")) == [ids["library"]]
        assert _ids(_read(session, ids["left"], "prepared")) == []
        broad = _read(session, ids["library"], "source")
        assert all(item["kind"] == "inferred" for item in broad["items"])
        assert _ids(_read(session, ids["library"], "ancestor")) == [
            ids["source"],
            ids["left"],
            ids["right"],
        ]
        assert _ids(_read(session, ids["library"], "member")) == [ids["run"]]
        assert _ids(_read(session, ids["run"], "ancestor")) == []
        assert _ids(_read(session, ids["holder"], "origin")) == []
        assert _ids(_read(session, ids["library"], "evidence")) == [ids["receipt"]]
        run = _read(session, ids["run"], "represented")
        assert run["meta"]["complete"]
        assert _ids(run) == [ids[k] for k in ("source", "other", "left", "right")]
        chain = run["items"][0]["witness"]
        assert [h["lineage_euid"] for h in chain] == [
            edges["library", "run"],
            edges["left", "library"],
            edges["source", "left"],
        ]
        assert all(h["direction"] == "child_to_parent" for h in chain)
        assert all(h["lineage_revision"] >= 1 for h in chain)
        assert all(
            h["source_revision"] >= 1 and h["target_revision"] >= 1 for h in chain
        )
        explanation = explain(
            session,
            ExplainQuery(
                **_request(ids["run"], "represented"), target_euid=ids["source"]
            ),
            registry=_registry(),
            tenant_scope=None,
            visibility=SemanticVisibility.rls_only(),
        )
        assert explanation["items"] == run["items"][:1]


def test_true_pool_keeps_both_material_sources_and_excludes_receipt(db, graph):
    from daylily_tapdb.models import generic_instance

    ids, _ = graph
    with connection(db) as conn, conn.session_scope(commit=True) as session:
        factory = InstanceFactory(TemplateManager(), domain_code="Z")
        pool = create(session, "pooled material")
        for name, label in (
            ("library", "input_to"),
            ("peer", "input_to"),
            ("receipt", "qualifies_for_pool"),
        ):
            item = session.query(generic_instance).filter_by(euid=ids[name]).one()
            factory.link_instances(session, item, pool, label)
        pool_key = pool.euid
    with connection(db) as conn, conn.session_scope(read_snapshot=True) as session:
        expected = {
            ids[k] for k in ("source", "left", "right", "library", "other", "peer")
        }
        assert set(_ids(_read(session, pool_key, "ancestor"))) == expected
        assert _ids(_read(session, ids["run"], "ancestor")) == []
        assert ids["peer"] not in _ids(_read(session, ids["library"], "ancestor"))


def test_shared_location_is_terminal_and_producers_remain_distinct(db, graph):
    ids, _ = graph
    with connection(db) as conn, conn.session_scope(read_snapshot=True) as session:
        for name, producer in (
            ("registration", "library"),
            ("second_registration", "peer"),
        ):
            assert _ids(_read(session, ids[name], "producer")) == [ids[producer]]
            result = _read(session, ids[name], "stored")
            assert _ids(result) == [ids["location"]]
            assert result["items"][0]["boundary"] == "external_reference"
            assert "properties" not in str(result)
        assert _ids(_read(session, ids["location"], "producer")) == []


def test_policy_applies_before_discovery_and_does_not_leak_hidden_support(db, graph):
    ids, edges = graph
    with connection(db) as conn, conn.session_scope(read_snapshot=True) as session:
        policy = SemanticVisibility(
            instance=lambda node: node.euid != ids["left"],
            lineage=lambda edge: edge.euid != edges["source", "right"],
        )
        result = _read(session, ids["library"], "ancestor", policy=policy)
        assert _ids(result) == [ids["right"]]
        assert ids["left"] not in str(result)
        assert edges["source", "right"] not in str(result)
        with pytest.raises(LookupError):
            _read(session, ids["left"], "ancestor", policy=policy)
        with pytest.raises(LookupError):
            _read(session, ids["run"], "represented", scope=frozenset({str(uuid4())}))
        restricted = SemanticVisibility(
            instance=lambda node: node.euid != ids["library"],
            lineage=lambda _: true(),
            coverage_complete=False,
        )
        with pytest.raises(SemanticIncompleteError) as error:
            _read(session, ids["holder"], "origin", policy=restricted)
        assert error.value.meta["restricted"]
        partial = _read(
            session, ids["holder"], "origin", policy=restricted, mode="partial"
        )
        assert partial["items"] == [] and not partial["meta"]["complete"]
        assert not partial["meta"]["truncated"]


@pytest.mark.parametrize(
    "field", ["max_depth", "max_nodes", "max_edges", "max_results"]
)
def test_strict_withholds_incomplete_sets_and_exploration_is_explicit(db, graph, field):
    ids, _ = graph
    with connection(db) as conn, conn.session_scope(read_snapshot=True) as session:
        with pytest.raises(SemanticIncompleteError) as error:
            _read(session, ids["run"], "represented", **{field: 1})
        assert field in error.value.meta["truncation_reasons"]
        result = _read(session, ids["run"], "represented", mode="partial", **{field: 1})
        assert result["meta"]["partial"] and result["meta"]["truncated"]
        assert field in result["meta"]["truncation_reasons"]
        with pytest.raises(ValueError, match="unknown rule version"):
            _read(session, ids["run"], "represented", rule_version="2")


def test_withdrawing_one_support_changes_the_witness_then_removes_the_conclusion(
    db, graph
):
    ids, edges = graph

    def proof():
        with connection(db) as conn, conn.session_scope(read_snapshot=True) as session:
            return explain(
                session,
                ExplainQuery(
                    **_request(ids["library"], "ancestor"), target_euid=ids["source"]
                ),
                registry=_registry(),
                tenant_scope=None,
                visibility=SemanticVisibility.rls_only(),
            )["items"]

    def withdraw(edge):
        actor = replace(context(), correction_reason="Withdraw the incorrect input")
        with connection(db) as conn, conn.session_scope() as session:
            plan = HistoryService(session).plan_correction(
                [
                    {
                        "euid": edge,
                        "record_type": "lineage",
                        "fields": {"is_deleted": True},
                    }
                ],
                operation_id=actor.operation_id,
                reason=actor.correction_reason,
            )

        def authorize(session, row, changes):
            if row.euid != edge or changes != {"is_deleted": True}:
                raise PermissionError("only the selected input can be withdrawn")

        with connection(db, actor) as conn, conn.session_scope(commit=True) as session:
            return HistoryService(
                session, owner_validators={"daylily-tapdb": authorize}
            ).apply_correction(plan)

    before = proof()
    first, last = edges["source", "left"], edges["source", "right"]
    assert before[0]["witness"][-1]["lineage_euid"] == first
    assert first in withdraw(first)["revisions"]
    assert proof()[0]["witness"][-1]["lineage_euid"] == last
    assert last in withdraw(last)["revisions"]
    assert proof() == []


def test_exact_writer_version_and_active_state_are_required(db):
    from daylily_tapdb.graph_contracts.v0 import V0_CONTRACT, attach_v0_edge_metadata

    registry = _registry(
        predicates=(_predicate("origin"),),
        rules=(_rule("origin", "MATERIAL_FROM_SUBJECT", writer_contract=V0_CONTRACT),),
    )
    factory = InstanceFactory(TemplateManager(), domain_code="Z")
    with connection(db) as conn, conn.session_scope(commit=True) as session:
        source, target = create(session), create(session)
        for endpoint, state in ((target, "active"), (create(session), "withdrawn")):
            edge = factory.link_instances(
                session, source, endpoint, "MATERIAL_FROM_SUBJECT"
            )
            attach_v0_edge_metadata(
                edge,
                dict(
                    edge_type="MATERIAL_FROM_SUBJECT",
                    semantic_source={"euid": source.euid, "role": "source"},
                    semantic_target={"euid": endpoint.euid, "role": "target"},
                    asserted_by_system="catalog",
                    evidence_refs=[source.euid],
                    correlation_id=str(uuid4()),
                    causation_id=str(uuid4()),
                    edge_state=state,
                ),
            )
        root, expected = source.euid, target.euid
    with connection(db) as conn, conn.session_scope(read_snapshot=True) as session:
        query = SemanticQuery(**_request(root, "origin"))
        options = dict(tenant_scope=None, visibility=SemanticVisibility.rls_only())
        assert _ids(related(session, query, registry=registry, **options)) == [expected]
        unannotated = _registry(
            predicates=registry.predicates,
            rules=(_rule("origin", "MATERIAL_FROM_SUBJECT"),),
        )
        assert _ids(related(session, query, registry=unannotated, **options)) == []
        other_version = _registry(
            predicates=registry.predicates,
            rules=(
                _rule(
                    "origin",
                    "MATERIAL_FROM_SUBJECT",
                    version="2.0",
                    writer_contract=V0_CONTRACT,
                ),
            ),
        )
        assert _ids(related(session, query, registry=other_version, **options)) == []


def test_api_auth_and_explanation_without_a_gui(db, graph):
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient

    from daylily_tapdb.web.semantics import semantic_router

    ids, _ = graph

    def scoped_session():
        with connection(db) as conn, conn.session_scope(read_snapshot=True) as session:
            yield session

    def authorize():
        raise HTTPException(status_code=403, detail="denied")

    app = FastAPI()
    app.include_router(
        semantic_router(
            registry=_registry(),
            tenant_scope=None,
            session_dependency=scoped_session,
            visibility_dependency=authorize,
        )
    )
    path = "/api/semantics/v1"
    with TestClient(app) as client:
        assert client.get(path + "/describe").status_code == 403
        app.dependency_overrides[authorize] = SemanticVisibility.rls_only
        assert client.get(path + "/describe").json()["version"] == "1"
        body = _request(ids["run"], "represented", max_depth=1)
        response = client.post(path + "/related", json=body)
        assert response.status_code == 409
        assert "items" not in response.json()["detail"]
        body["mode"] = "partial"
        assert client.post(path + "/related", json=body).json()["meta"]["partial"]
        query = _request(ids["library"], "ancestor", target_euid=ids["source"])
        answer = client.post(path + "/explain", json=query)
        assert _ids(answer.json()) == [ids["source"]]
        query["tenant_scope"] = []
        assert client.post(path + "/explain", json=query).status_code == 422
