"""Source-to-receipt and correction contracts using only persisted native identities."""

import json
from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO
from uuid import uuid4

import pytest

from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.connection import TAPDBConnection
from daylily_tapdb.history import HistoryService
from daylily_tapdb.ingestion.contracts import IngestionError
from daylily_tapdb.ingestion.readers import FileProfile, SourceRegistry
from daylily_tapdb.ingestion.service import IngestionService
from daylily_tapdb.ingestion.write import ImportScope
from daylily_tapdb.models import generic_instance, generic_instance_lineage
from daylily_tapdb.revisions import RevisionConflict, apply_guarded_fields
from daylily_tapdb.runtime_principal import bind_runtime_principal, operator_session
from daylily_tapdb.semantics import Role
from daylily_tapdb.services.assertion_corrections import (
    InputRule,
    Observed,
    Replacement,
    replace_input,
)
from tests import test_integrity_v11 as integrity

Instance = generic_instance
Edge = generic_instance_lineage
db = integrity.db

PRODUCT = "set/generic/generic/1.0/"
OBSERVATION = "message/webhook/event/1.0/"
OWNER = "daylily-tapdb"


def _catalog():
    return {
        "properties": {
            "source_type": "json",
            "connection_key": "supplier",
            "read": {
                "items": "$.products[*]",
                "record_key": ["sku"],
                "source_revision": "rev",
            },
            "mappings": [
                {
                    "name": "catalog",
                    "template_code": PRODUCT,
                    "on_change": "update_with_history",
                    "fields": {
                        "sku": {"from": "sku", "cast": "string"},
                        "price": {
                            "from": "price.amount",
                            "cast": "decimal",
                            "unit": "USD",
                        },
                        "options": {"from": "options", "cast": "json"},
                    },
                },
                {
                    "name": "price",
                    "template_code": OBSERVATION,
                    "on_change": "append_observation",
                    "fields": {
                        "price": {
                            "from": "price.amount",
                            "cast": "decimal",
                            "unit": "USD",
                        }
                    },
                    "relationships": [
                        {
                            "direction": "parent",
                            "relationship_type": "observed_price",
                            "target_mapping": "catalog",
                            "target_key": ["sku"],
                        }
                    ],
                },
            ],
        }
    }


@pytest.fixture
def tenant(db, tmp_path):
    tenant_id = uuid4()
    cfg = dict(
        get_db_config(config_path=str(db["config_path"])),
        user="adapter_" + uuid4().hex[:12],
        tenant_id=str(tenant_id),
    )
    with operator_session(cfg) as conn, conn.begin():
        conn.exec_driver_sql(
            f'CREATE ROLE "{cfg["user"]}" LOGIN NOINHERIT NOSUPERUSER NOCREATEDB '
            "NOCREATEROLE NOBYPASSRLS"
        )
        conn.exec_driver_sql(
            f'GRANT CONNECT ON DATABASE "{cfg["database"]}" TO "{cfg["user"]}"'
        )
    file = tmp_path / "runtime.json"
    bind_runtime_principal(cfg, receipt_path=file)
    bind_runtime_principal(cfg, receipt_path=file, apply=True)
    actor = integrity.context()

    @contextmanager
    def session_for(operation_id, reason=None):
        attribution = (
            replace(actor, operation_id=operation_id, correction_reason=reason)
            if operation_id is not None
            else actor
        )
        with (
            TAPDBConnection(
                db_url=f"postgresql://{cfg['user']}:@localhost:{db['port']}/{db['database']}",
                db_user=cfg["user"],
                app_username=actor.actor_subject,
                domain_code="Z",
                owner_repo_name=OWNER,
                issuance_profile={"version": 1, "mode": "canonical"},
                schema_name=db["schema_name"],
                engine_type="local",
                allow_global_rows=True,
                tenant_id=cfg["tenant_id"],
                config_identity=str(db["config_path"]),
                attribution=attribution,
            ) as connection,
            connection.session_scope(commit=operation_id is not None) as session,
        ):
            yield session

    scope = ImportScope(
        tenant_id,
        "Z",
        OWNER,
        actor.actor_issuer,
        actor.actor_subject,
        lambda action, details: True,
    )
    return scope, session_for


@pytest.fixture
def store(tenant):
    scope, session_for = tenant
    products = [
        {
            "sku": sku,
            "price": {"amount": "12"},
            "rev": "first",
            "options": {"sizes": [1, 2]},
        }
        for sku in ("paper", "ink")
    ]
    opens = []

    def source(target):
        opens.append(target.value)
        return SourceRegistry(
            {
                "supplier": FileProfile(
                    "json", lambda: BytesIO(json.dumps({"products": products}).encode())
                )
            }
        )

    service = IngestionService(
        scope=scope, session_for=session_for, registry_for=source
    )
    return service, products, opens


def _register(service, supplier="north"):
    return service.configure(
        name="catalog",
        namespace="supplier",
        kind="dataset",
        value=supplier,
        json_addl=_catalog(),
        operation_id="setup-" + supplier,
    )


def _apply(service, binding, operation):
    return service.apply(
        binding["adapter"],
        expected_revision=binding["revision"],
        operation_id=operation,
    )


def test_two_products_reorder_correction_and_idempotency(store):
    service, products, opens = store
    binding = _register(service)
    assert _register(service) == binding
    assert not opens
    assert (
        len(
            service.preview(binding["adapter"], expected_revision=binding["revision"])[
                "rows"
            ]
        )
        == 4
    )
    first = _apply(service, binding, "initial")
    assert first["records"] == 2 and first["outcomes"] == {"created": 4}
    products.reverse()
    again = _apply(service, first, "reordered")
    assert again["outcomes"] == {"unchanged": 4}
    products[0].update(price={"amount": "15"}, rev="corrected")
    changed = _apply(service, again, "adjust")
    assert changed["outcomes"] == {"updated": 1, "created": 1, "unchanged": 2}
    opens.clear()
    assert changed == _apply(service, again, "adjust") == service.receipt("adjust")
    assert opens == []
    with pytest.raises(RevisionConflict):
        _apply(service, first, "adjust")
    with service.session_for(None) as session:
        product = (
            session.query(Instance).filter_by(name="catalog", category="set").all()
        )
        assert len(product) == 2
        ink = next(
            row for row in product if row.json_addl["properties"]["sku"] == "ink"
        )
        assert ink.json_addl["properties"]["price"] == "15"
        assert ink.json_addl["properties"]["options"] == {"sizes": [1, 2]}
        observations = (
            session.query(Instance)
            .join(Edge, Edge.child_instance_uid == Instance.uid)
            .filter(
                Edge.parent_instance_uid == ink.uid,
                Edge.relationship_type == "observed_price",
            )
            .all()
        )
        assert sorted(row.json_addl["properties"]["price"] for row in observations) == [
            "12",
            "15",
        ]
    assert _apply(service, _register(service, "south"), "distinct")["outcomes"] == {
        "created": 4
    }


def test_rejected_unit_leaves_checkpoint_and_local_edits_intact(store):
    service, products, _ = store
    binding = _register(service)
    products.append(products[0])
    with pytest.raises(IngestionError, match="duplicate record key"):
        _apply(service, binding, "invalid")
    products.pop()
    first = _apply(service, binding, "valid")
    products[0]["price"]["amount"] = "15"
    with pytest.raises(RevisionConflict, match="same source revision"):
        _apply(service, first, "disputed")
    products[0]["rev"] = "second"
    with service.session_for("local") as session:
        for target in (
            session.query(Instance).filter_by(category="set", name="catalog").all()
        ):
            apply_guarded_fields(
                session,
                target,
                {"name": "locally edited"},
                expected_revision=target.record_revision,
            )
    with pytest.raises(RevisionConflict):
        _apply(service, first, "changed")
    with pytest.raises(LookupError):
        service.receipt("changed")
    assert service.definition(first["adapter"])["revision"] == first["revision"]
    incompatible = _catalog()
    incompatible["properties"]["mappings"][0]["on_change"] = "append_observation"
    with pytest.raises(RevisionConflict):
        service.revise(
            first["adapter"],
            json_addl=incompatible,
            operation_id="edit",
            expected_revision=first["revision"],
        )


def test_no_source_access_without_permission_and_no_receipt_after_interruption(store):
    service, _, opens = store
    binding = _register(service)
    denied = IngestionService(
        scope=replace(service.scope, authorize=lambda op, ctx: op != "read_source"),
        session_for=service.session_for,
        registry_for=service.registry_for,
    )
    with pytest.raises(PermissionError):
        _apply(denied, binding, "denied")
    assert opens == []

    def interrupted():
        raise OSError("private location")

    service.registry_for = lambda _: SourceRegistry(
        {"supplier": FileProfile("json", interrupted)}
    )
    with pytest.raises(IngestionError, match="source read failed"):
        _apply(service, binding, "interrupted")
    with pytest.raises(LookupError):
        service.receipt("interrupted")


def test_typed_json_changes_reach_the_projection_before_checkpoint(store):
    service, products, _ = store
    products[:] = products[:1]
    products[0]["options"] = {"values": [True, {"enabled": 0}]}
    first = _apply(service, _register(service), "initial")

    with service.session_for(None) as session:
        row = session.query(Instance).filter_by(category="set", name="catalog").one()
        prior_revision = row.record_revision

    # These lists compare equal in Python. JSON booleans and numbers differ.
    products[0].update(options={"values": [1, {"enabled": False}]}, rev="second")
    changed = _apply(service, first, "changed-types")
    assert changed["outcomes"] == {"updated": 1, "unchanged": 1}
    with service.session_for(None) as session:
        row = session.query(Instance).filter_by(category="set", name="catalog").one()
        values = row.json_addl["properties"]["options"]["values"]
        assert type(values[0]) is int and values[0] == 1
        assert values[1]["enabled"] is False
        assert row.record_revision == prior_revision + 1
    assert _apply(service, changed, "same-types")["outcomes"] == {"unchanged": 2}


def test_revising_database_parameters_preserves_the_new_json_type(store):
    service, _, opens = store
    definition = _catalog()
    properties = definition["properties"]
    properties["source_type"] = "postgresql"
    properties["read"] = {
        "record_key": ["sku"],
        "selector": "approved_catalog",
        "parameters": {"selection": True},
    }
    binding = service.configure(
        name="catalog",
        namespace="supplier",
        kind="dataset",
        value="north",
        json_addl=definition,
        operation_id="configure-selector",
    )
    properties["read"]["parameters"]["selection"] = 1
    revised = service.revise(
        binding["adapter"],
        expected_revision=binding["revision"],
        json_addl=definition,
        operation_id="revise-selector",
    )
    current = service.definition(binding["adapter"])
    parameters = current["json_addl"]["properties"]["read"]["parameters"]
    assert type(parameters["selection"]) is int and parameters["selection"] == 1
    assert current["revision"] == revised["revision"] == binding["revision"] + 1
    assert opens == []


@pytest.mark.parametrize("change", ["local_edit", "retired_target", "retired_edge"])
def test_changed_append_requires_the_last_observation_and_its_projection(store, change):
    from daylily_tapdb.ingestion.templates import PROJECTION_RELATION

    service, products, _ = store
    products[:] = products[:1]
    first = _apply(service, _register(service), "initial")
    products[0].update(price={"amount": "15"}, rev="second")
    second = _apply(service, first, "second-amount")
    with service.session_for("intervening-change") as session:
        observations = session.query(Instance).filter_by(
            category="message", name="price"
        )
        latest = next(
            row for row in observations if row.json_addl["properties"]["price"] == "15"
        )
        subject = latest
        if change == "retired_edge":
            subject = (
                session.query(Edge)
                .filter_by(
                    child_instance_uid=latest.uid, relationship_type=PROJECTION_RELATION
                )
                .one()
            )
        fields = (
            {"name": "edited locally"}
            if change == "local_edit"
            else {"is_deleted": True}
        )
        apply_guarded_fields(
            session, subject, fields, expected_revision=subject.record_revision
        )

    products[0].update(price={"amount": "18"}, rev="third")
    with pytest.raises(RevisionConflict):
        _apply(service, second, "third-amount")
    with pytest.raises(LookupError):
        service.receipt("third-amount")
    assert service.definition(second["adapter"])["revision"] == second["revision"]
    with service.session_for(None) as session:
        # The catalog mapping is written first. A later conflict rolls it back.
        product = (
            session.query(Instance).filter_by(category="set", name="catalog").one()
        )
        assert product.json_addl["properties"]["price"] == "15"


def test_append_requires_authority_to_retain_the_last_observation(store):
    service, products, _ = store
    products[:] = products[:1]
    first = _apply(service, _register(service), "initial")
    products[0].update(price={"amount": "15"}, rev="second")

    def authorize(action, details):
        return action != "retain" or details["target"].category != "message"

    restricted = IngestionService(
        scope=replace(service.scope, authorize=authorize),
        session_for=service.session_for,
        registry_for=service.registry_for,
    )
    with pytest.raises(PermissionError):
        _apply(restricted, first, "append-denied")
    with pytest.raises(LookupError):
        service.receipt("append-denied")


def test_all_replays_require_current_receipt_permission_before_disclosure(store):
    service, _, opens = store
    binding = _register(service)
    updated = _catalog()
    updated["properties"]["mappings"][0]["fields"]["price"]["unit"] = "EUR"
    revision = {
        "expected_revision": binding["revision"],
        "operation_id": "edit",
        "json_addl": updated,
    }
    revised = service.revise(binding["adapter"], **revision)
    _apply(service, revised, "initial")
    opens.clear()
    restricted = IngestionService(
        scope=replace(service.scope, authorize=lambda op, ctx: op != "receipt"),
        session_for=service.session_for,
        registry_for=service.registry_for,
    )
    with pytest.raises(PermissionError):
        restricted.receipt("initial")
    with pytest.raises(PermissionError):
        _register(restricted)
    with pytest.raises(PermissionError):
        restricted.revise(binding["adapter"], **revision)
    with pytest.raises(PermissionError):
        _apply(restricted, revised, "initial")
    assert opens == []


def test_receipt_permission_applies_if_another_caller_commits_during_extraction(store):
    service, _, _ = store
    binding = _register(service)
    winner = {}

    def overlapping_source(target):
        # The first caller has left the read transaction. A second authorized
        # invocation of the same command commits before the first takes its lock.
        winner.update(_apply(service, binding, "overlap"))
        return service.registry_for(target)

    restricted = IngestionService(
        scope=replace(service.scope, authorize=lambda op, ctx: op != "receipt"),
        session_for=service.session_for,
        registry_for=overlapping_source,
    )
    with pytest.raises(PermissionError):
        _apply(restricted, binding, "overlap")
    assert winner == service.receipt("overlap")


def test_template_version_conflict_keeps_the_ingestion_http_contract():
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from daylily_tapdb.factory import TemplateVersionError
    from daylily_tapdb.web.ingestion import ingestion_router

    def configure(**kwargs):
        raise TemplateVersionError("Target template version is retired")

    app = FastAPI()
    app.include_router(
        ingestion_router(
            service_dependency=lambda: SimpleNamespace(configure=configure)
        )
    )
    with TestClient(app) as client:
        response = client.post(
            "/api/ingestion/v1/adapters",
            json={
                "name": "catalog",
                "namespace": "supplier",
                "kind": "dataset",
                "value": "north",
                "json_addl": _catalog(),
                "operation_id": "configure-catalog",
            },
        )
    assert response.status_code == 409
    assert response.headers["X-TapDB-Error"] == "template_version"
    assert response.json() == {"detail": "Target template version is retired"}


@pytest.mark.parametrize(
    ("relationship", "historical_contract"),
    [("consumed_input", None), ("RUN_CONSUMED", "earlier_catalog_writer")],
)
def test_input_substitution_replays_and_keeps_historical_endpoints(
    tenant,
    relationship,
    historical_contract,
):
    from daylily_tapdb.factory import InstanceFactory
    from daylily_tapdb.graph_contracts.v0 import V0_CONTRACT, build_v0_edge_metadata
    from daylily_tapdb.semantics import (
        NativeRule,
        Predicate,
        SemanticQuery,
        SemanticRegistry,
        SemanticVisibility,
        related,
    )
    from daylily_tapdb.templates import TemplateManager

    scope, session_for = tenant
    factory = InstanceFactory(TemplateManager(), domain_code=scope.domain)
    contracts = (historical_contract, V0_CONTRACT) if historical_contract else (None,)
    registry = SemanticRegistry(
        service_id="catalog",
        version="1",
        roles=(
            Role(name="input", templates=(PRODUCT,)),
            Role(name="consumer", templates=(OBSERVATION,)),
        ),
        predicates=(Predicate(name="uses", source="consumer", target="input"),),
        rules=tuple(
            NativeRule(
                predicate="uses",
                relationship_type=relationship,
                direction="child_to_parent",
                version="1.0.0",
                writer_contract=label,
            )
            for label in contracts
        ),
    )
    rule = InputRule(owner=OWNER, registry=registry, predicate="uses", max_inputs=1)

    def observed(row):
        return Observed(euid=row.euid, revision=row.record_revision)

    with session_for("prepare") as s:

        def create(code, name):
            return factory.create_instance(
                s, code, name, create_children=False, tenant_id=scope.tenant_id
            )

        old, new = create(PRODUCT, "first file"), create(PRODUCT, "replacement file")
        consumer = create(OBSERVATION, "analysis")
        proof = create(OBSERVATION, "selection decision")

        def assertion(parent, *, state="active"):
            edge = factory.link_instances(s, parent, consumer, relationship)
            if historical_contract:
                # Historical record fixture. The current writer emits TAPDB_V0.
                metadata = build_v0_edge_metadata(
                    edge_type=relationship,
                    edge_state=state,
                    asserted_by_system=OWNER,
                    semantic_source={"euid": parent.euid, "role": "input"},
                    semantic_target={"euid": consumer.euid, "role": "consumer"},
                    evidence_refs=[proof.euid],
                    correlation_id="original",
                    causation_id=proof.euid,
                )
                metadata["contract"] = historical_contract
                changes = {"json_addl": {"properties": {"v0_edge": metadata}}}
            elif state != "active":
                changes = {"bstatus": state}
            else:
                return edge
            apply_guarded_fields(
                s, edge, changes, expected_revision=edge.record_revision
            )
            return edge

        edge = assertion(old)
        # Neither a mismatched template nor a retired assertion fills the slot.
        assertion(create(OBSERVATION, "unrelated role"))
        inactive = create(PRODUCT, "retired input")
        retired = assertion(inactive, state="withdrawn")
        proposal = Replacement(
            operation_id="correct-input",
            reason="Owner corrected the selection",
            rule_version=rule.version,
            previous=observed(old),
            replacement=observed(new),
            consumer=observed(consumer),
            assertion=observed(edge),
            evidence=[observed(proof)],
        )
        rejected = proposal.model_copy(
            update={
                "operation_id": "inactive-input",
                "assertion": observed(retired),
                "previous": observed(inactive),
            }
        )

    def read_input():
        query = SemanticQuery(
            root_euid=proposal.consumer.euid,
            rule_version=registry.version,
            predicate="uses",
            max_nodes=10,
            max_edges=10,
            max_depth=1,
            max_results=1,
        )
        with session_for(None) as s:
            answer = related(
                s,
                query,
                registry=registry,
                tenant_scope=frozenset({str(scope.tenant_id)}),
                visibility=SemanticVisibility.rls_only(),
            )
        (item,) = answer["items"]
        (hop,) = item["witness"]
        return item["euid"], hop["lineage_euid"], hop["version"], hop["writer_contract"]

    assert read_input() == (
        proposal.previous.euid,
        proposal.assertion.euid,
        "1.0.0",
        historical_contract,
    )
    with session_for(None) as s:
        before = HistoryService(s).capture_boundary()

    def submit(request, allowed=True):
        with session_for(request.operation_id, request.reason) as s:
            return replace_input(
                s,
                request,
                rule=rule,
                authorize=lambda *_: allowed,
                owner_validators={OWNER: lambda *_: None},
            )

    with pytest.raises(RevisionConflict, match="active input rule"):
        submit(rejected)
    with session_for("amend-decision") as s:
        proof = s.query(Instance).filter_by(euid=proposal.evidence[0].euid).one()
        apply_guarded_fields(
            s,
            proof,
            {"name": "revised decision"},
            expected_revision=proposal.evidence[0].revision,
        )
        amended = observed(proof)
    with pytest.raises(RevisionConflict):
        submit(proposal)
    proposal = proposal.model_copy(update={"evidence": [amended]})
    with pytest.raises(PermissionError):
        submit(proposal, allowed=False)
    first = submit(proposal)
    assert first["withdrawn"] == proposal.assertion.euid
    assert first["evidence_refs"] == [amended.model_dump()]
    assert first["previous_contract"] == historical_contract
    assert first["lineage_version"] == "1.0.0"
    assert read_input() == (
        proposal.replacement.euid,
        first["asserted"],
        "1.0.0",
        V0_CONTRACT if historical_contract else None,
    )
    assert not first["replayed"]
    assert submit(proposal) == {**first, "replayed": True}
    with pytest.raises(PermissionError):
        submit(proposal, allowed=False)
    with pytest.raises(RevisionConflict):
        submit(proposal.model_copy(update={"operation_id": "competing-correction"}))
    with session_for(None) as s:
        prior = HistoryService(s).object_at(
            first["withdrawn"], record_type="lineage", boundary=before
        )
        assert prior["state"]["is_deleted"] is False
        assert (
            s.query(Instance)
            .filter(
                Instance.euid.in_([proposal.previous.euid, proposal.replacement.euid]),
                Instance.is_deleted.is_(False),
            )
            .count()
            == 2
        )
        active = s.query(Edge).filter_by(euid=first["asserted"], is_deleted=False).one()
        assert active.euid == first["asserted"]
        assert (
            active.parent_instance_uid
            == s.query(Instance).filter_by(euid=proposal.replacement.euid).one().uid
        )
        assert (
            active.child_instance_uid
            == s.query(Instance).filter_by(euid=proposal.consumer.euid).one().uid
        )
