"""Focused TapDB 11 qualification; isolated native PostgreSQL, never production."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from typer.testing import CliRunner

from daylily_tapdb.audit import query_audit_trail
from daylily_tapdb.cli import app
from daylily_tapdb.cli.context import clear_cli_context, set_cli_context
from daylily_tapdb.connection import TAPDBConnection
from daylily_tapdb.factory import InstanceFactory
from daylily_tapdb.security_context import Attribution
from daylily_tapdb.templates.manager import TemplateManager


def context(subject="person-not-a-uuid"):
    return Attribution(
        "human", "qualification", subject, "tapdb-test", str(uuid4()), str(uuid4())
    )


def connection(pg, attribution=True):
    return TAPDBConnection(
        db_url=pg["dsn"],
        db_user=pg["user"],
        app_username="display-only",
        domain_code="Z",
        owner_repo_name="daylily-tapdb",
        issuance_profile={"version": 1, "mode": "canonical"},
        schema_name=pg["schema_name"],
        engine_type="local",
        allow_global_rows=True,
        config_identity=str(pg["config_path"]),
        attribution=context() if attribution is True else attribution or None,
    )


@pytest.fixture(scope="module")
def db(pg_instance, tmp_path_factory):
    from tests.postgres_fences import disposable_postgres_target

    # A restore reviews the entire source, including prior issuers and rows.
    # Keep its history independent of writes by unrelated fixture modules.
    target = disposable_postgres_target(
        pg_instance, tmp_path_factory.mktemp("integrity")
    )
    clear_cli_context()
    set_cli_context(
        client_id="testclient",
        database_name="testdb",
        config_path=target["config_path"],
    )
    runner = CliRunner()
    for args in [["db", "schema", "apply"], ["db", "data", "seed"]]:
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output + repr(result.exception)
    yield target
    from admin.db_metrics import stop_all_writers

    stop_all_writers()
    clear_cli_context()


def create(session, name="qualification record"):
    return InstanceFactory(TemplateManager(), domain_code="Z").create_instance(
        session,
        template_code="message/webhook/event/1.0/",
        name=name,
    )


def _scope_fixture(db, tmp_path, relationship="derived_from"):
    import json
    from dataclasses import asdict

    auth = tmp_path / "attribution.json"
    auth.write_text(json.dumps(asdict(context("reviewer"))))
    import yaml

    tenant = str(uuid4())
    cfg = yaml.safe_load(db["config_path"].read_text())
    cfg["target"]["tenant_id"] = tenant
    config = tmp_path / "tapdb-config.yaml"
    config.write_text(yaml.safe_dump(cfg))
    config.chmod(0o600)
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        parent, child = create(s, "source"), create(s, "other source")
        edge = InstanceFactory(TemplateManager(), domain_code="Z").link_instances(
            s, parent, child, relationship
        )
        s.flush()
        sources = [parent.euid, child.euid]
        edge_key = edge.euid
    request = {
        "target": {
            "database": db["database"],
            "schema_name": db["schema_name"],
            "owner_repo_name": "daylily-tapdb",
            "domain_code": "Z",
            "config_path": str(config),
            "operator_user": db["operator_user"],
        },
        "actor": "reviewer",
        "operation_id": str(uuid4()),
        "reason": "Assign both native endpoints to the approved tenant",
        "approval_ref": "local-review",
        "migration_receipt_sha256": "a" * 64,
        "tenant_authority_sha256": "b" * 64,
        "tenant_id": tenant,
        "source_euids": sources,
        "allowed_templates": ["message/webhook/event/1.0/"],
        "retire_lineage_euids": [],
    }
    return request, edge_key, config, auth


def test_reviewed_scope_correction_binds_revision_and_replays_receipt(
    db, tmp_path, monkeypatch
):
    from daylily_tapdb.services.scope_corrections import (
        load_scope_document,
        write_scope_document,
    )

    monkeypatch.setattr("daylily_tapdb.cli.objects._dry_run_requested", lambda: False)
    request, _, config, auth = _scope_fixture(db, tmp_path)
    inputs, preview = tmp_path / "request.json", tmp_path / "preview.json"
    write_scope_document(str(inputs), request)
    runner = CliRunner()

    def invoke(command, path, *args):
        result = runner.invoke(
            app,
            [
                "--config",
                str(config),
                "--attribution",
                str(auth),
                "objects",
                "scope-correct",
                command,
                *args,
                "--receipt",
                str(path),
            ],
        )
        if result.exception:
            raise result.exception
        return load_scope_document(str(path))

    plan = invoke("preview", preview, "--request", str(inputs))
    assert len(plan["before"]["lineages"]) == 1
    args = ["--plan", str(preview), "--expected-plan-sha256", plan["sha256"]]
    assert invoke("status", tmp_path / "begin.json", *args)["status"] == "not_applied"
    receipt = invoke("apply", tmp_path / "apply.json", *args)
    assert receipt["status"] == "committed"
    assert invoke("status", tmp_path / "status.json", *args) == receipt
    assert invoke("apply", tmp_path / "retry.json", *args) == receipt


def test_scope_retirement_requires_precise_tenant_and_complete_transition(db, tmp_path):
    from datetime import UTC, datetime
    from uuid import UUID

    from daylily_tapdb.external_references import (
        ExternalIdentifierTarget,
        ExternalLinkSpec,
        ExternalReferenceService,
    )
    from daylily_tapdb.models.instance import generic_instance
    from daylily_tapdb.services.object_operations import (
        ObjectSelector,
        soft_delete_object,
    )
    from daylily_tapdb.services.scope_corrections import (
        apply_scope_correction,
        get_scope_correction_status,
        preview_scope_correction,
        scope_correction_transaction,
    )

    request, edge, config, _ = _scope_fixture(
        db, tmp_path, "external_relation:identifies"
    )
    request["retire_lineage_euids"] = [edge]
    tenant = UUID(request["tenant_id"])
    with TAPDBConnection(
        db_url=db["operator_dsn"],
        db_user=db["operator_user"],
        app_username="reviewer",
        connection_role="operator",
        domain_code="Z",
        owner_repo_name="daylily-tapdb",
        issuance_profile={"version": 1, "mode": "canonical"},
        schema_name=db["schema_name"],
        engine_type="local",
        allow_global_rows=True,
        tenant_id=tenant,
        config_identity=str(config),
        attribution=context("reviewer"),
    ) as conn:
        with conn.session_scope(commit=False) as s:
            with pytest.raises(PermissionError, match="tenant"):
                preview_scope_correction(s, {**request, "tenant_id": str(uuid4())})
            plan = preview_scope_correction(s, request)
            args = plan, plan["sha256"]
            with pytest.raises(ValueError, match="requires native XRF"):
                apply_scope_correction(s, *args)
            with pytest.raises(RuntimeError, match="retirement was not completed"):
                with scope_correction_transaction(s, *args):
                    pass
            assert get_scope_correction_status(s, *args)["status"] == "not_applied"
        with (
            conn.session_scope(commit=True) as s,
            scope_correction_transaction(s, *args) as receipt,
        ):
            source = s.get(generic_instance, plan["before"]["sources"][0]["uid"])
            target = ExternalIdentifierTarget(
                "qualification", "order", str(uuid4()), "tenant", tenant
            )
            ExternalReferenceService(s).attach(
                source,
                ExternalLinkSpec(
                    target, "identifies", "tapdb-test", datetime.now(UTC), "reviewed"
                ),
                expected_source_revision=source.record_revision,
            )
            soft_delete_object(
                s,
                ObjectSelector(euid=edge, record_type="lineage"),
                actor=request["actor"],
                dry_run=False,
                expected_revision=plan["before"]["lineages"][0]["record_revision"] + 1,
            )
        with conn.session_scope(commit=False) as s:
            assert (
                get_scope_correction_status(s, *args)["receipt_euid"]
                == receipt["receipt_euid"]
            )
            with pytest.raises(ValueError, match="already committed"):
                with scope_correction_transaction(s, *args):
                    pass


def test_full_revision_and_attribution(db):
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        obj = create(s)
        s.flush()
        s.refresh(obj)
        assert obj.record_revision == 1
        entries = query_audit_trail(s, euid=obj.euid)
        assert len(entries) == 1
        assert entries[0].euid == obj.euid != entries[0].audit_euid
        assert entries[0].record_table == "generic_instance"
        assert entries[0].before_state is None
        assert entries[0].after_state["name"] == obj.name
        assert entries[0].attribution["actor_subject"] == "person-not-a-uuid"
        assert entries[0].attribution["database_principal"] == db["user"]
        obj.name = "changed"
        s.flush()
        s.refresh(obj)
        assert obj.record_revision == 2
        rows = query_audit_trail(s, euid=obj.euid, order="asc")
        assert [r.name for r in rows] == ["qualification record", "changed"]
        assert all(r.current_context["name"] == "changed" for r in rows)
        assert all(r.current_context["euid"] == obj.euid for r in rows)


@pytest.mark.parametrize(
    "command",
    [
        "UPDATE audit_log SET is_deleted=true",
        "DELETE FROM audit_log",
        "TRUNCATE audit_log",
        "INSERT INTO audit_log (rel_table_name) VALUES ('generic_instance')",
    ],
)
def test_runtime_cannot_write_audit(db, command):
    with connection(db) as conn:
        with pytest.raises(DBAPIError):
            with conn.session_scope(commit=True) as s:
                s.execute(text(command))


def test_missing_attribution_fails_domain_write(db):
    with connection(db, attribution=False) as conn:
        with pytest.raises(DBAPIError, match="contract mismatch"):
            with conn.session_scope(commit=True) as s:
                create(s)
                s.flush()


def test_history_boundaries_and_rollback(db):
    from daylily_tapdb.history import HistoryService
    from daylily_tapdb.models.instance import generic_instance

    with connection(db) as conn, conn.session_scope(commit=True) as s:
        obj = create(s, "before boundary")
        identity = obj.euid
    with connection(db) as conn, conn.session_scope() as s:
        boundary = HistoryService(s).capture_boundary()
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        obj = s.query(generic_instance).filter_by(euid=identity).one()
        obj.name = "after boundary"
    with connection(db) as conn, conn.session_scope() as s:
        history = HistoryService(s)
        assert (
            history.object_at(identity, record_type="instance", boundary=boundary)[
                "state"
            ]["name"]
            == "before boundary"
        )
        assert (
            history.object_at(identity, record_type="instance", revision=2)["state"][
                "name"
            ]
            == "after boundary"
        )
        obj = s.query(generic_instance).filter_by(euid=identity).one()
        obj.name = "will rollback"
        s.flush()
    with connection(db) as conn, conn.session_scope() as s:
        assert len(query_audit_trail(s, euid=identity)) == 2


def test_stale_correction_and_durable_retry(db):
    from dataclasses import replace

    from daylily_tapdb.history import HistoryError, HistoryService

    attr = replace(context(), correction_reason="Qualification correction")
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        obj = create(s, "original")
        identity = obj.euid
    with connection(db) as conn, conn.session_scope() as s:
        plan = HistoryService(s).plan_correction(
            [
                {
                    "euid": identity,
                    "record_type": "instance",
                    "fields": {"name": "corrected"},
                }
            ],
            operation_id=attr.operation_id,
            reason=attr.correction_reason,
        )
    with connection(db) as conn, conn.session_scope() as s:
        with pytest.raises(HistoryError, match="attribution"):
            HistoryService(s).apply_correction(plan)
        with pytest.raises(HistoryError, match="invalid correction plan"):
            HistoryService(s).apply_correction({**plan, "reason": "unreviewed"})
    with connection(db, attr) as conn:
        with pytest.raises(HistoryError, match="owner validator"):
            with conn.session_scope(commit=True) as s:
                HistoryService(s).apply_correction(plan)
    validators = {"daylily-tapdb": lambda session, obj, fields: None}
    with connection(db, attr) as conn, conn.session_scope(commit=True) as s:
        receipt = HistoryService(s, owner_validators=validators).apply_correction(plan)
        assert receipt["replayed"] is False
    with connection(db, attr) as conn, conn.session_scope(commit=True) as s:
        replay = HistoryService(s, owner_validators=validators).apply_correction(plan)
        assert replay["euid"] == receipt["euid"] and replay["replayed"] is True
        assert len(query_audit_trail(s, euid=identity)) == 2


def test_independent_reference_and_annotation(db):
    from daylily_tapdb.external_references import (
        ExternalIdentifierTarget,
        ExternalReferenceService,
    )

    target = ExternalIdentifierTarget(
        namespace="qualification",
        kind="tube",
        value=str(uuid4()),
        scope="public_global",
    )
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        service = ExternalReferenceService(s)
        assert service.resolve(target) is None
        ref = service.register(target)
        assert service.register(target).euid == ref.euid
        assert service.resolve(target).euid == ref.euid
        annotation = service.annotate(
            ref, authority="tapdb-test", key="display", data={"name": "external tube"}
        )
        s.refresh(annotation)
        revision = annotation.record_revision
        assert annotation.euid != ref.euid
        same = service.annotate(
            ref,
            authority="tapdb-test",
            key="display",
            data={"name": "renamed"},
            expected_revision=revision,
        )
        assert same.euid == annotation.euid
        assert service.resolve(target).euid == ref.euid


def test_boundary_excludes_later_commit_even_older_timestamp(db):
    from daylily_tapdb.history import HistoryService
    from daylily_tapdb.models.instance import generic_instance

    with connection(db) as conn, conn.session_scope(commit=True) as s:
        identity = create(s, "committed first").euid
    with connection(db) as first, first.session_scope(commit=True) as pending:
        obj = pending.query(generic_instance).filter_by(euid=identity).one()
        obj.name = "pending at boundary"
        pending.flush()
        with connection(db) as second, second.session_scope() as s:
            token = HistoryService(s).capture_boundary()
    with connection(db) as conn, conn.session_scope() as s:
        assert (
            HistoryService(s).object_at(
                identity, record_type="instance", boundary=token
            )["state"]["name"]
            == "committed first"
        )


def test_savepoint_abort_and_pooled_context(db):
    with connection(db) as conn:
        with conn.session_scope(commit=True) as s:
            kept = create(s, "kept")
            with pytest.raises(RuntimeError):
                with s.begin_nested():
                    discarded = create(s, "discarded")
                    lost_id = discarded.euid
                    raise RuntimeError("abort savepoint")
            assert query_audit_trail(s, euid=lost_id) == []
            assert len(query_audit_trail(s, euid=kept.euid)) == 1
        conn.attribution = None
        with pytest.raises(DBAPIError, match="contract mismatch"):
            with conn.session_scope(commit=True) as s:
                create(s, "must not inherit prior actor")


def test_soft_delete_reactivation_and_noop(db):
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        obj = create(s)
        s.execute(
            text("UPDATE generic_instance SET name=name WHERE uid=:uid"),
            {"uid": obj.uid},
        )
        assert len(query_audit_trail(s, euid=obj.euid)) == 1
        s.execute(text("DELETE FROM generic_instance WHERE uid=:uid"), {"uid": obj.uid})
        s.refresh(obj)
        assert obj.is_deleted and obj.record_revision == 2
        obj.is_deleted = False
        s.flush()
        rows = query_audit_trail(s, euid=obj.euid, order="asc")
        assert [r.after_state["is_deleted"] for r in rows] == [False, True, False]


def test_uid_collisions_resolve_correct_table(db):
    with connection(db) as conn, conn.session_scope() as s:
        pair = s.execute(
            text(
                "SELECT t.euid,i.euid FROM generic_template t JOIN generic_instance i ON i.uid=t.uid LIMIT 1"
            )
        ).one()
        for euid, kind in zip(
            pair, ["generic_template", "generic_instance"], strict=True
        ):
            rows = query_audit_trail(s, euid=euid)
            assert rows and all(
                r.record_table == kind and r.current_context["euid"] == euid
                for r in rows
            )


def test_api_cli_python_read_parity(db):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from daylily_tapdb.external_references import (
        ExternalIdentifierTarget,
        ExternalReferenceService,
    )
    from daylily_tapdb.gui.integrity import integrity_router
    from daylily_tapdb.web.runtime import dispose_all_runtime_engines

    value = str(uuid4())
    payload = {
        "target_type": "opaque",
        "namespace": "qualification",
        "kind": "tube",
        "value": value,
        "scope": "public_global",
    }
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        ref = ExternalReferenceService(s).register(
            ExternalIdentifierTarget(
                namespace="qualification",
                kind="tube",
                value=value,
                scope="public_global",
            )
        )
        identity = ref.euid
    app_http = FastAPI()

    async def authenticated():
        return {"username": "qualification", "uid": 1, "role": "admin"}

    app_http.include_router(
        integrity_router(
            config_path=str(db["config_path"]),
            require_user=authenticated,
            require_admin=authenticated,
        )
    )
    with TestClient(app_http) as client:
        result = client.post("/api/integrity/read/resolve", json=payload)
        assert result.status_code == 200, result.text
        assert result.json()["reference"]["euid"] == identity
        denied = client.post("/api/integrity/read/register", json=payload)
        assert denied.status_code == 404
    dispose_all_runtime_engines()
    path = db["config_path"].parent / "resolve-reference.json"
    path.write_text(__import__("json").dumps(payload))
    result = CliRunner().invoke(app, ["references", "resolve", "--payload", str(path)])
    assert result.exit_code == 0, result.output
    assert __import__("json").loads(result.output)["reference"]["euid"] == identity


def test_repeated_adoption_is_rejected(db, tmp_path):
    from daylily_tapdb.cli.db_config import get_db_config
    from daylily_tapdb.integrity_lifecycle import plan_adoption
    from daylily_tapdb.runtime_principal import operator_session

    cfg = get_db_config(config_path=str(db["config_path"]))
    with operator_session(cfg) as conn:
        with pytest.raises(ValueError, match="repeated adoption"):
            with conn.begin():
                plan_adoption(conn, cfg, receipts_dir=tmp_path)


def test_reference_claims_serialize_and_edges_reject_stale(db):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, datetime

    from daylily_tapdb.external_references import (
        ExternalIdentifierTarget,
        ExternalLinkSpec,
        ExternalReferenceService,
    )
    from daylily_tapdb.models.instance import generic_instance
    from daylily_tapdb.revisions import RevisionConflict

    target = ExternalIdentifierTarget(
        namespace="qualification",
        kind="tube",
        value=str(uuid4()),
        scope="public_global",
    )

    def claim(_):
        with connection(db) as conn, conn.session_scope(commit=True) as s:
            return ExternalReferenceService(s).register(target).euid

    with ThreadPoolExecutor(max_workers=2) as pool:
        identities = list(pool.map(claim, [1, 2]))
    assert len(set(identities)) == 1
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        source = create(s)
        source_id = source.euid
        s.refresh(source)
        source_rev = source.record_revision
        spec = ExternalLinkSpec(
            target, "participates", "tapdb-test", datetime.now(UTC), "qualified"
        )
        result = ExternalReferenceService(s).attach(
            source, spec, expected_source_revision=source_rev
        )
        s.refresh(result.lineage)
        lineage_rev = result.lineage.record_revision
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        source = s.query(generic_instance).filter_by(euid=source_id).one()
        result = ExternalReferenceService(s).detach(
            source,
            target,
            expected_source_revision=source_rev,
            expected_lineage_revision=lineage_rev,
            relationship_type="participates",
            assertion_authority="tapdb-test",
            deactivated_at=datetime.now(UTC),
            deactivation_provenance="qualification",
        )
        assert result.status == "deactivated"
    with connection(db) as conn:
        with pytest.raises(RevisionConflict):
            with conn.session_scope(commit=True) as s:
                source = s.query(generic_instance).filter_by(euid=source_id).one()
                ExternalReferenceService(s).attach(
                    source,
                    spec,
                    expected_source_revision=source_rev,
                    expected_lineage_revision=lineage_rev,
                )


def test_historical_graph_keeps_cycle_and_is_local(db):
    from daylily_tapdb.history import HistoryService
    from daylily_tapdb.models.lineage import generic_instance_lineage

    with connection(db) as conn, conn.session_scope(commit=True) as s:
        a = create(s, "cycle a")
        b = create(s, "cycle b")
        identity = a.euid
        for parent, child in [(a, b), (b, a)]:
            s.add(
                generic_instance_lineage(
                    name="cycle",
                    parent_instance_uid=parent.uid,
                    child_instance_uid=child.uid,
                    polymorphic_discriminator="generic_instance_lineage",
                    category="lineage",
                    type="lineage",
                    subtype="generic",
                    version="1.0",
                    bstatus="active",
                    relationship_type="related",
                    is_singleton=False,
                    json_addl={},
                )
            )
    with connection(db) as conn, conn.session_scope() as s:
        history = HistoryService(s)
        token = history.capture_boundary()
        graph = history.graph_at([identity], boundary=token)
        assert len(graph["nodes"]) == 2 and len(graph["edges"]) == 2
        assert graph["complete"] and not graph["external_expansion"]
        small = history.graph_at([identity], boundary=token, max_depth=0)
        assert len(small["nodes"]) == 1 and small["complete"] is False


def test_history_graph_limits_only_active_edges_at_the_boundary(db, monkeypatch):
    from daylily_tapdb.history import HistoryError, HistoryService
    from daylily_tapdb.services.object_operations import (
        ObjectSelector,
        soft_delete_object,
    )

    # Exercise the production limit and its sentinel with three native edges.
    monkeypatch.setattr("daylily_tapdb.history._MAX_GRAPH_EDGES", 1)
    factory = InstanceFactory(TemplateManager(), domain_code="Z")
    with connection(db) as conn:
        with conn.session_scope(commit=True) as s:
            parent = create(s)
            root = parent.euid
            links = [factory.link_instances(s, parent, create(s)) for _ in range(3)]
            retired = [(edge.euid, edge.record_revision) for edge in links[:2]]
            kept = links[-1].euid
        with conn.session_scope() as s:
            before = HistoryService(s).capture_boundary()
        with conn.session_scope(commit=True) as s:
            for euid, revision in retired:
                soft_delete_object(
                    s,
                    ObjectSelector(euid=euid, record_type="lineage"),
                    actor="qualification",
                    dry_run=False,
                    expected_revision=revision,
                )
        with conn.session_scope() as s:
            history = HistoryService(s)
            after = history.capture_boundary()
            with pytest.raises(HistoryError, match="edge limit"):
                history.graph_at([root], boundary=before)
            graph = history.graph_at([root], boundary=after)
            assert graph["complete"] and len(graph["nodes"]) == 2
            assert [edge["euid"] for edge in graph["edges"]] == [kept]
            for euid, _ in retired:
                state = history.object_at(euid, record_type="lineage", boundary=after)
                assert state["state"]["is_deleted"]


def test_repair_cli_pins_subject_and_attributes_both_writes(db, tmp_path):
    import json

    from daylily_tapdb.history import HistoryService

    with connection(db) as conn, conn.session_scope(commit=True) as s:
        subject = create(s)
        key, revision = subject.euid, subject.record_revision
        # Older records named a subject in JSON without a durable link. The
        # new write must neither change them nor reinterpret them as edges.
        prior = InstanceFactory(TemplateManager(), domain_code="Z").create_instance(
            s,
            "evidence/repair/record/1.0/",
            "Historical repair",
            properties={"subject_euid": key, "reason": "historical observation"},
        )
        prior_key = prior.euid
    with connection(db) as conn, conn.session_scope() as s:
        before = HistoryService(s).capture_boundary()

    attribution = context("reviewer")
    auth = tmp_path / "attribution.json"
    auth.write_text(attribution.to_json())
    result = CliRunner().invoke(
        app,
        [
            "--config",
            str(db["config_path"]),
            "--attribution",
            str(auth),
            "repair",
            "create",
            key,
            "--actor",
            "display-only",
            "--reason",
            "record proposed correction",
            "--payload-json",
            '{"color":"blue"}',
        ],
    )
    assert result.exit_code == 0, result.output + repr(result.exception)
    receipt = json.loads(result.output)
    assert receipt["subject_record_revision"] == revision
    assert receipt["template_code"] == "evidence/repair/record/1.0/"
    with connection(db) as conn, conn.session_scope() as s:
        history = HistoryService(s)
        after = history.capture_boundary()
        assert history.graph_at([key], boundary=before)["edges"] == []
        graph = history.graph_at([key], boundary=after)
        nodes = {row["euid"]: row["state"] for row in graph["nodes"]}
        assert prior_key not in nodes
        assert history.object_at(
            prior_key, record_type="instance", boundary=before
        ) == history.object_at(prior_key, record_type="instance", boundary=after)
        assert nodes[key]["record_revision"] == revision
        record = nodes[receipt["repair_euid"]]
        assert record["json_addl"]["properties"]["subject_record_revision"] == revision
        (edge,) = graph["edges"]
        assert edge["euid"] == receipt["lineage_euid"]
        assert edge["state"]["relationship_type"] == "has_repair_evidence"
        assert edge["state"]["parent_instance_uid"] == nodes[key]["uid"]
        assert edge["state"]["child_instance_uid"] == record["uid"]
        audits = query_audit_trail(s, operation_id=attribution.operation_id)
        assert {row.euid for row in audits} == {
            receipt["repair_euid"],
            receipt["lineage_euid"],
        }
        assert all(row.attribution["actor_subject"] == "reviewer" for row in audits)


def test_repair_retains_record_revision_for_non_instance_subjects(db):
    from daylily_tapdb.validation import create_repair_record

    manager = TemplateManager()
    factory = InstanceFactory(manager, domain_code="Z")
    with connection(db) as conn, conn.session_scope() as s:
        template = manager.get_template(
            s, "message/webhook/event/1.0/", domain_code="Z"
        )
        edge = factory.link_instances(s, create(s), create(s))
        for kind, subject in (("template", template), ("lineage", edge)):
            revision = subject.record_revision
            receipt = create_repair_record(
                s,
                domain_code="Z",
                subject_euid=subject.euid,
                actor="reviewer",
                reason="review historical definition",
                repair_payload={},
            )
            assert receipt["properties"]["subject_record_type"] == kind
            assert receipt["properties"]["subject_record_revision"] == revision
            assert receipt["lineage_euid"] is None
            assert receipt["relationship_type"] is None


def test_repair_link_failure_leaves_no_unlinked_record(db, monkeypatch):
    from daylily_tapdb.validation import create_repair_record

    attempted = []

    def reject(self, session, parent, child, *, relationship_type):
        attempted.append(child.euid)
        raise ValueError("link rejected")

    monkeypatch.setattr(InstanceFactory, "link_instances", reject)
    with connection(db) as conn, conn.session_scope() as s:
        subject = create(s)
        with pytest.raises(ValueError, match="link rejected"):
            create_repair_record(
                s,
                domain_code="Z",
                subject_euid=subject.euid,
                actor="reviewer",
                reason="proposed correction",
                repair_payload={},
            )
        (record_euid,) = attempted
        assert query_audit_trail(s, euid=record_euid) == []
        assert len(query_audit_trail(s, euid=subject.euid)) == 1


def test_history_frontier_obeys_snapshot_across_retirement_and_missing_seeds(db):
    from daylily_tapdb.history import HistoryError, HistoryService
    from daylily_tapdb.services.object_operations import (
        ObjectSelector,
        soft_delete_object,
    )

    with connection(db) as conn:
        with conn.session_scope(commit=True) as s:
            parent, child = create(s, "parent"), create(s, "child")
            edge = InstanceFactory(TemplateManager(), domain_code="Z").link_instances(
                s, parent, child
            )
            s.flush()
            keys = [parent.euid, child.euid]
            lineage_key, rev = edge.euid, edge.record_revision
            with pytest.raises(HistoryError, match="preceding writes"):
                HistoryService(s).capture_boundary()
        with conn.session_scope() as s:
            before = HistoryService(s).capture_boundary()
        with conn.session_scope(commit=True) as s:
            soft_delete_object(
                s,
                ObjectSelector(euid=lineage_key, record_type="lineage"),
                actor="qualification",
                dry_run=False,
                expected_revision=rev,
            )
            later = create(s, "future seed").euid
        with conn.session_scope() as s:
            history = HistoryService(s)
            after = history.capture_boundary()
            prior = history.graph_at(keys[:1], boundary=before)
            assert [row["euid"] for row in prior["edges"]] == [lineage_key]
            graph = history.graph_at(keys[:1], boundary=after)
            assert (
                graph["edges"] == [] and len(graph["nodes"]) == 1 and graph["complete"]
            )
            partial = history.graph_at(keys[:1], boundary=before, max_nodes=1)
            assert not partial["complete"] and len(partial["nodes"]) == 1
            missing = history.graph_at([later], boundary=before)
            assert missing["missing_seeds"] == [later] and not missing["complete"]
            assert (
                history.object_at(later, record_type="instance", boundary=before)[
                    "state"
                ]
                is None
            )
            report = history.describe()
            assert (
                report["audit_evidence"]
                and not report["time_filters_are_commit_boundaries"]
            )
            for query in (
                {"revision": True},
                {"revision": 99999},
                {"boundary": after, "revision": rev},
                {"boundary": before, "epoch": str(uuid4())},
                {"boundary": "!invalid"},
                {"boundary": 7},
            ):
                with pytest.raises(HistoryError):
                    history.object_at(keys[0], record_type="instance", **query)
            with pytest.raises(HistoryError, match="node limit"):
                history.graph_at(keys, boundary=before, max_nodes=1)
            with pytest.raises(HistoryError, match="bounded"):
                history.graph_at([], boundary=before)
            change = {
                "euid": keys[0],
                "record_type": "instance",
                "fields": {"name": "reviewed"},
            }
            for invalid in (
                [],
                [change, change],
                [{**change, "fields": {"euid": later}}],
            ):
                with pytest.raises(HistoryError):
                    history.plan_correction(
                        invalid, operation_id=str(uuid4()), reason="reviewed"
                    )
            with pytest.raises(HistoryError, match="invalid correction plan"):
                history.apply_correction({"changes": [change]})


def test_stale_object_write_fails_without_lost_change(db):
    from daylily_tapdb.revisions import RevisionConflict
    from daylily_tapdb.services.object_operations import ObjectSelector, update_object

    with connection(db) as conn, conn.session_scope(commit=True) as s:
        obj = create(s)
        identity = obj.euid
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        update_object(
            s,
            ObjectSelector(euid=identity),
            {"name": "first"},
            actor="display",
            dry_run=False,
            expected_revision=1,
        )
    with connection(db) as conn:
        with pytest.raises(RevisionConflict):
            with conn.session_scope(commit=True) as s:
                update_object(
                    s,
                    ObjectSelector(euid=identity),
                    {"name": "stale overwrite"},
                    actor="display",
                    dry_run=False,
                    expected_revision=1,
                )
        with conn.session_scope() as s:
            assert query_audit_trail(s, euid=identity)[0].after_state["name"] == "first"


def test_real_backup_restore_preserves_history_and_changes_epoch(db, tmp_path):
    from daylily_tapdb.backup import service, verify
    from daylily_tapdb.backup.errors import BackupVerificationError
    from daylily_tapdb.cli.db_config import get_backup_settings, get_db_config
    from daylily_tapdb.runtime_principal import operator_session

    cfg = dict(get_db_config(config_path=str(db["config_path"])))
    settings = dict(get_backup_settings(config_path=str(db["config_path"])))
    settings.update(
        config_dir=str(tmp_path), storage_uri=f"file://{tmp_path / 'store'}"
    )
    from daylily_tapdb.history import HistoryError, HistoryService

    with connection(db) as runtime, runtime.session_scope(commit=True) as session:
        history_identity = create(session, "restored historical object").euid
    with connection(db) as runtime, runtime.session_scope() as session:
        boundary = HistoryService(session).capture_boundary()
    with operator_session(cfg) as conn, conn.begin():
        conn.execute(
            text("SELECT set_config('search_path',:schema,true)"),
            {"schema": cfg["schema_name"]},
        )
        old_epoch = conn.execute(
            text("SELECT epoch::text FROM tapdb_history_epoch WHERE active")
        ).scalar_one()
        old_audit = conn.execute(text("SELECT count(*) FROM audit_log")).scalar_one()
    backup = service.create_backup(cfg, settings)
    try:
        result = verify.restore_backup(
            cfg,
            settings,
            backup_id=backup.backup_id,
            options=verify.RestoreOptions(
                target_database="integrity_restore_" + uuid4().hex[:12]
            ),
            recovery_source={"purpose": "isolated_rehearsal"},
        )
    except BackupVerificationError as exc:
        exc.add_note(str(exc.detail.get("checks", [])))
        raise
    assert not any(c.failed for c in result.checks), [
        c.to_payload() for c in result.checks if c.failed
    ]
    restored = dict(cfg, database=result.target_database)
    with operator_session(restored) as conn, conn.begin():
        conn.execute(
            text("SELECT set_config('search_path',:schema,true)"),
            {"schema": cfg["schema_name"]},
        )
        new_epoch = conn.execute(
            text("SELECT epoch::text FROM tapdb_history_epoch WHERE active")
        ).scalar_one()
        assert new_epoch != old_epoch
        from sqlalchemy.orm import Session

        from daylily_tapdb.integrity_lifecycle import _context

        _context(conn, restored, "inspect-restored-history")
        with Session(bind=conn) as lookup:
            assert (
                HistoryService(lookup).object_at(
                    history_identity,
                    record_type="instance",
                    revision=1,
                    epoch=old_epoch,
                )["state"]["name"]
                == "restored historical object"
            )
            with pytest.raises(HistoryError, match="epoch"):
                HistoryService(lookup).object_at(
                    history_identity, record_type="instance", boundary=boundary
                )
        assert (
            conn.execute(text("SELECT count(*) FROM audit_log")).scalar_one()
            == old_audit
        )
        assert (
            conn.execute(
                text(
                    "SELECT count(*) FROM tapdb_history_epoch WHERE epoch=CAST(:epoch AS uuid)"
                ),
                {"epoch": old_epoch},
            ).scalar_one()
            == 1
        )
        assert (
            conn.execute(
                text(
                    "SELECT count(*) FROM tapdb_history_baseline WHERE epoch=CAST(:epoch AS uuid)"
                ),
                {"epoch": new_epoch},
            ).scalar_one()
            > 0
        )


def test_exact_10111_adoption_preserves_original_evidence(db, tmp_path):
    import hashlib
    import json
    from pathlib import Path

    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    from daylily_tapdb.cli.db_config import get_db_config
    from daylily_tapdb.euid import HistoricalParts, parse_euid
    from daylily_tapdb.integrity_lifecycle import (
        _context,
        adopt_integrity,
        plan_adoption,
    )
    from daylily_tapdb.runtime_principal import operator_session

    assets = Path(__file__).parent / "fixtures" / "integrity_10111"
    manifest = json.loads((assets / "manifest.json").read_text())
    assert manifest["commit"] == "8fb344ecac341dcf29fc84faf9d1e0bd0af2bd4c"
    cfg = dict(get_db_config(config_path=str(db["config_path"])))
    cfg["database"] = "integrity_old_" + uuid4().hex[:12]
    control = dict(cfg, database="postgres")
    engine = create_engine(
        db["operator_dsn"], isolation_level="AUTOCOMMIT", poolclass=NullPool
    )
    with engine.connect() as conn:
        conn.exec_driver_sql('CREATE DATABASE "' + cfg["database"] + '"')
    engine.dispose()
    with operator_session(cfg) as conn, conn.begin():
        conn.exec_driver_sql('CREATE SCHEMA "' + cfg["schema_name"] + '"')
        conn.execute(
            text("SELECT set_config('search_path',:schema,true)"),
            {"schema": cfg["schema_name"]},
        )
        for name in (
            "tapdb_schema.sql",
            "rls.sql",
            "runtime_identity_authorization.sql",
        ):
            data = (assets / name).read_bytes()
            assert hashlib.sha256(data).hexdigest() == manifest["sha256"][name]
            conn.exec_driver_sql(data.decode().replace("%", "%%"))
        _context(conn, cfg, "legacy-fixture")
        conn.exec_driver_sql(
            "CREATE SEQUENCE tpx_instance_seq; CREATE SEQUENCE edg_instance_seq; CREATE SEQUENCE adt_instance_seq"
        )
        conn.execute(
            text(
                "INSERT INTO tapdb_identity_prefix_config(entity,domain_code,issuer_app_code,prefix) VALUES ('generic_template',:domain,:owner,'TPX'),('generic_instance_lineage',:domain,:owner,'EDG'),('audit_log',:domain,:owner,'ADT')"
            ),
            {"domain": cfg["domain_code"], "owner": cfg["owner_repo_name"]},
        )
        template = conn.execute(
            text(
                "INSERT INTO generic_template(name,polymorphic_discriminator,category,type,subtype,version,instance_prefix,bstatus,is_singleton) VALUES ('Historical message','generic_template','message','webhook','event','1.0','MSG','active',false) RETURNING uid"
            )
        ).scalar_one()
        identity = conn.execute(
            text(
                "INSERT INTO generic_instance(name,polymorphic_discriminator,category,type,subtype,version,template_uid,bstatus) VALUES ('Legacy name','generic_instance','message','webhook','event','1.0',:template,'active') RETURNING euid"
            ),
            {"template": template},
        ).scalar_one()
        conn.execute(
            text(
                "UPDATE generic_instance SET name='Retained legacy name' WHERE euid=:euid"
            ),
            {"euid": identity},
        )
    # The historical trigger persisted this key with the check attached.
    # Its owning release, rather than its spelling, selects the reader.
    parsed = parse_euid(identity, spec_version="1.0.1")
    assert isinstance(parsed, HistoricalParts)
    assert parsed.format_version == 2
    assert parsed.canonical == identity
    assert parsed.domain_code == cfg["domain_code"]
    assert parsed.prefix == "MSG"
    # Retain the existing exact-source restore contract; restoration is not adoption.
    from daylily_tapdb.backup import service, verify
    from daylily_tapdb.backup.source_contract import capture_source_contract
    from daylily_tapdb.cli.db_config import get_backup_settings

    settings = dict(get_backup_settings())
    settings.update(
        config_dir=str(tmp_path), storage_uri=f"file://{tmp_path / 'old-store'}"
    )
    with operator_session(cfg, isolation_level="REPEATABLE READ") as conn, conn.begin():
        _context(conn, cfg, "capture-legacy-source")
        contract = capture_source_contract(
            conn,
            schema_name=cfg["schema_name"],
            target=service.inventory_target(cfg),
            source_version="10.1.11",
        )
    backup = service.create_backup(cfg, settings, source_contract=contract)
    restored = verify.restore_backup(
        cfg,
        settings,
        backup_id=backup.backup_id,
        options=verify.RestoreOptions(
            target_database="legacy_restore_" + uuid4().hex[:12]
        ),
        recovery_source={"purpose": "isolated_rehearsal"},
    )
    assert restored.ok, restored.to_payload()
    assert restored.principal_binding_required
    assert any(
        c.id == "history.adoption_required" and c.status == "warn"
        for c in restored.checks
    )

    journal = tmp_path / "legacy-adoption"
    journal.mkdir()
    with operator_session(cfg, isolation_level="REPEATABLE READ") as conn, conn.begin():
        # This bounded adoption path requires its bundled prefix generators to
        # exist. The source fixture predates them; provision through the native
        # existing-generator control, not an adoption fallback.
        from daylily_tapdb.sequences import ensure_instance_prefix_sequence

        _context(conn, cfg, "legacy-fixture-prefixes")
        for prefix in ("WX", "WSX", "XX", "AY", "MSG", "GVR", "XRF"):
            ensure_instance_prefix_sequence(conn, prefix)
    with operator_session(cfg, isolation_level="REPEATABLE READ") as conn, conn.begin():
        plan = plan_adoption(conn, cfg, receipts_dir=journal)
    result = adopt_integrity(cfg, control, plan=plan, receipts_dir=journal)
    assert result["fence_released"]
    with operator_session(cfg) as conn, conn.begin():
        _context(conn, cfg, "inspect-adopted")
        state = conn.execute(
            text(
                "SELECT state FROM tapdb_history_baseline WHERE rel_table_euid_fk=:euid"
            ),
            {"euid": identity},
        ).scalar_one()
        assert state["name"] == "Retained legacy name" and state["record_revision"] == 0
        assert result["templates"]["inserted"] == 2
        assert (
            conn.execute(
                text(
                    "SELECT count(*) FROM audit_log WHERE rel_table_euid_fk=:euid AND json_addl->>'format'='tapdb.revision/v1'"
                ),
                {"euid": identity},
            ).scalar_one()
            == 0
        )
        conn.execute(
            text(
                "UPDATE generic_instance SET name='First attributed revision' WHERE euid=:euid"
            ),
            {"euid": identity},
        )
        revision = conn.execute(
            text("SELECT record_revision FROM generic_instance WHERE euid=:euid"),
            {"euid": identity},
        ).scalar_one()
        assert revision == 1
        assert (
            conn.execute(
                text(
                    "SELECT count(*) FROM audit_log WHERE rel_table_euid_fk=:euid AND json_addl->>'format'='tapdb.revision/v1'"
                ),
                {"euid": identity},
            ).scalar_one()
            == 1
        )


def test_inherited_audit_privileges_and_role_assumption_are_rejected(db):
    from daylily_tapdb.audit_storage import audit_writer_role, enforce_audit_read_grants
    from daylily_tapdb.cli.db_config import get_db_config
    from daylily_tapdb.runtime_principal import operator_session

    cfg = get_db_config(config_path=str(db["config_path"]))
    schema = cfg["schema_name"]
    inherited = "qualification_audit_" + uuid4().hex[:12]
    writer = audit_writer_role(cfg["database"], schema)
    with connection(db) as conn:
        with pytest.raises(DBAPIError):
            with conn.session_scope() as s:
                s.execute(text('SET ROLE "' + writer + '"'))
        with pytest.raises(DBAPIError):
            with conn.session_scope() as s:
                s.execute(text("SELECT record_insert()"))
    with operator_session(cfg) as conn, conn.begin():
        conn.exec_driver_sql('CREATE ROLE "' + inherited + '" NOLOGIN')
        conn.exec_driver_sql(f'GRANT UPDATE ON "{schema}".audit_log TO "{inherited}"')
        conn.exec_driver_sql(f'GRANT "{inherited}" TO "{db["user"]}"')
    try:
        with operator_session(cfg) as conn:
            with pytest.raises(ValueError, match="inherited"):
                with conn.begin():
                    enforce_audit_read_grants(
                        conn, database=cfg["database"], schema=schema
                    )
    finally:
        with operator_session(cfg) as conn, conn.begin():
            conn.exec_driver_sql(f'REVOKE "{inherited}" FROM "{db["user"]}"')
    # A stale direct column grant is actually removed, not merely hidden by RLS.
    with operator_session(cfg) as conn, conn.begin():
        conn.exec_driver_sql(
            f'GRANT UPDATE (is_deleted) ON "{schema}".audit_log TO "{db["user"]}"'
        )
        enforce_audit_read_grants(conn, database=cfg["database"], schema=schema)
        assert not conn.execute(
            text("SELECT has_any_column_privilege(:role,:table,'UPDATE')"),
            {"role": db["user"], "table": f"{schema}.audit_log"},
        ).scalar_one()


def test_receipt_bound_legacy_audit_uid_revoke_preserves_trigger_audit(db, tmp_path):
    """Authored only: isolated fixture, no production or execution authorization."""
    from daylily_tapdb.cli.db_config import get_db_config
    from daylily_tapdb.runtime_principal import bind_runtime_principal, operator_session

    cfg = get_db_config(config_path=str(db["config_path"]))
    schema, runtime = cfg["schema_name"], cfg["user"]
    with operator_session(cfg) as conn, conn.begin():
        conn.exec_driver_sql(
            f'GRANT USAGE, SELECT ON SEQUENCE "{schema}".audit_log_uid_seq TO "{runtime}"'
        )
    receipt = tmp_path / "audit-uid-denial-bind.json"
    plan = bind_runtime_principal(cfg, receipt_path=receipt)
    assert plan["audit_uid_sequence_denial"]["revokes"] == [
        {
            "role": runtime,
            "role_oid": plan["principal"]["oid"],
            "privileges": ["SELECT", "USAGE"],
            "behavior": "RESTRICT",
        }
    ]
    with operator_session(cfg) as conn, conn.begin():
        assert conn.execute(
            text("SELECT has_sequence_privilege(:role,:seq,'USAGE')"),
            {"role": runtime, "seq": f"{schema}.audit_log_uid_seq"},
        ).scalar_one()
    result = bind_runtime_principal(cfg, apply=True, receipt_path=receipt)
    assert result["audit_uid_sequence_denial"]["effective_runtime_privileges_absent"]
    with connection(db) as conn:
        with pytest.raises(DBAPIError):
            with conn.session_scope() as session:
                session.execute(
                    text(f"SELECT nextval('\"{schema}\".audit_log_uid_seq')")
                )
        with conn.session_scope(commit=True) as session:
            item = create(session, name="audit writer remains authoritative")
            session.flush()
            assert len(query_audit_trail(session, euid=item.euid)) == 1


def test_mandatory_audit_failure_rolls_back_domain_change(db):
    from daylily_tapdb.audit_storage import audit_writer_role
    from daylily_tapdb.cli.db_config import get_db_config
    from daylily_tapdb.models.instance import generic_instance
    from daylily_tapdb.runtime_principal import operator_session

    cfg = get_db_config(config_path=str(db["config_path"]))
    schema = cfg["schema_name"]
    writer = audit_writer_role(cfg["database"], schema)
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        identity = create(s, "must survive failed audit").euid
    with operator_session(cfg) as conn, conn.begin():
        conn.exec_driver_sql(f'REVOKE INSERT ON "{schema}".audit_log FROM "{writer}"')
    try:
        with connection(db) as conn:
            with pytest.raises(DBAPIError):
                with conn.session_scope(commit=True) as s:
                    obj = s.query(generic_instance).filter_by(euid=identity).one()
                    obj.name = "must rollback"
    finally:
        with operator_session(cfg) as conn, conn.begin():
            conn.exec_driver_sql(f'GRANT INSERT ON "{schema}".audit_log TO "{writer}"')
    with connection(db) as conn, conn.session_scope() as s:
        obj = s.query(generic_instance).filter_by(euid=identity).one()
        assert obj.name == "must survive failed audit" and obj.record_revision == 1
        assert len(query_audit_trail(s, euid=identity)) == 1


def test_correction_stale_plan_and_unrelated_work(db):
    from dataclasses import replace

    from daylily_tapdb.history import HistoryService
    from daylily_tapdb.models.instance import generic_instance
    from daylily_tapdb.revisions import RevisionConflict

    attr = replace(context(), correction_reason="repair selected name")
    validators = {"daylily-tapdb": lambda session, obj, fields: None}
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        identity = create(s, "original").euid
    with connection(db) as conn, conn.session_scope() as s:
        plan = HistoryService(s).plan_correction(
            [
                {
                    "euid": identity,
                    "record_type": "instance",
                    "fields": {"name": "corrected"},
                }
            ],
            operation_id=attr.operation_id,
            reason=attr.correction_reason,
        )
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        obj = s.query(generic_instance).filter_by(euid=identity).one()
        obj.bstatus = "retain unrelated work"
    with connection(db, attr) as conn:
        with pytest.raises(RevisionConflict):
            with conn.session_scope(commit=True) as s:
                HistoryService(s, owner_validators=validators).apply_correction(plan)
        with conn.session_scope() as s:
            fresh = HistoryService(s).plan_correction(
                [
                    {
                        "euid": identity,
                        "record_type": "instance",
                        "fields": {"name": "corrected"},
                    }
                ],
                operation_id=attr.operation_id,
                reason=attr.correction_reason,
            )
        with conn.session_scope(commit=True) as s:
            HistoryService(s, owner_validators=validators).apply_correction(fresh)
        with conn.session_scope() as s:
            obj = s.query(generic_instance).filter_by(euid=identity).one()
            assert obj.name == "corrected" and obj.bstatus == "retain unrelated work"


def test_tenant_references_history_and_scope_cannot_leak(db, tmp_path):
    from daylily_tapdb.cli.db_config import get_db_config
    from daylily_tapdb.external_references import (
        ExternalIdentifierTarget,
        ExternalReferenceService,
    )
    from daylily_tapdb.history import HistoryService
    from daylily_tapdb.runtime_principal import bind_runtime_principal, operator_session

    configs = []
    for i in range(2):
        cfg = dict(
            get_db_config(config_path=str(db["config_path"])),
            user="integrity_tenant_" + uuid4().hex[:12],
            tenant_id=str(uuid4()),
        )
        with operator_session(cfg) as conn, conn.begin():
            conn.exec_driver_sql(
                f'CREATE ROLE "{cfg["user"]}" LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS'
            )
            conn.exec_driver_sql(
                f'GRANT CONNECT ON DATABASE "{cfg["database"]}" TO "{cfg["user"]}"'
            )
        receipt = tmp_path / f"tenant-{i}.json"
        bind_runtime_principal(cfg, receipt_path=receipt)
        bind_runtime_principal(cfg, receipt_path=receipt, apply=True)
        configs.append(cfg)

    def tenant_connection(cfg):
        return TAPDBConnection(
            db_url=f"postgresql://{cfg['user']}:@localhost:{db['port']}/{db['database']}",
            db_user=cfg["user"],
            app_username="tenant qualification",
            domain_code="Z",
            owner_repo_name="daylily-tapdb",
            issuance_profile={"version": 1, "mode": "canonical"},
            schema_name=db["schema_name"],
            engine_type="local",
            allow_global_rows=True,
            tenant_id=cfg["tenant_id"],
            config_identity=str(db["config_path"]),
            attribution=context(),
        )

    from uuid import UUID

    target = ExternalIdentifierTarget(
        namespace="qualification",
        kind="tube",
        value=str(uuid4()),
        scope="tenant",
        tenant_id=UUID(configs[0]["tenant_id"]),
    )
    with tenant_connection(configs[0]) as conn, conn.session_scope(commit=True) as s:
        identity = ExternalReferenceService(s).register(target).euid
    with tenant_connection(configs[1]) as conn:
        with conn.session_scope() as s:
            assert ExternalReferenceService(s).resolve(target) is None
            assert query_audit_trail(s, euid=identity) == []
            boundary = HistoryService(s).capture_boundary()
            assert (
                HistoryService(s).object_at(
                    identity, record_type="instance", boundary=boundary
                )["state"]
                is None
            )
        with pytest.raises(ValueError, match="current tenant"):
            with conn.session_scope(commit=True) as s:
                ExternalReferenceService(s).register(target)
        with pytest.raises(DBAPIError):
            with conn.session_scope(commit=True) as s:
                s.execute(
                    text("SELECT set_config('session.current_tenant_id',:tenant,true)"),
                    {"tenant": configs[0]["tenant_id"]},
                )
                create(s, "scope escalation rejected")


def test_competing_owner_bindings_are_serialized(db):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, datetime

    from daylily_tapdb.external_references import (
        ExternalIdentifierTarget,
        ExternalLinkSpec,
        ExternalReferenceService,
        TapDBObjectTarget,
    )
    from daylily_tapdb.models.instance import generic_instance
    from daylily_tapdb.models.lineage import generic_instance_lineage

    source_target = ExternalIdentifierTarget(
        namespace="qualification",
        kind="tube",
        value=str(uuid4()),
        scope="public_global",
    )
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        source = ExternalReferenceService(s).register(source_target)
        identity = source.euid
        revision = source.record_revision
        # These are actual persisted identities from the isolated owning store.
        targets = [create(s, "owner assertion target").euid for _ in range(2)]

    def bind(target_id):
        try:
            with connection(db) as conn, conn.session_scope(commit=True) as s:
                source = s.query(generic_instance).filter_by(euid=identity).one()

                def one_binding(session, subject, reference, spec):
                    count = (
                        session.query(generic_instance_lineage)
                        .filter_by(
                            parent_instance_uid=subject.uid,
                            relationship_type="verified_same_object",
                            is_deleted=False,
                        )
                        .count()
                    )
                    if count:
                        raise ValueError("consumer permits only one binding")

                spec = ExternalLinkSpec(
                    TapDBObjectTarget(
                        "qualification-owner",
                        target_id,
                        target_euid_spec_version="1.0.1",
                    ),
                    "verified_same_object",
                    "tapdb-test",
                    datetime.now(UTC),
                    "isolated owner fixture",
                )
                ExternalReferenceService(s).attach(
                    source,
                    spec,
                    expected_source_revision=revision,
                    owner_validator=one_binding,
                )
                return "bound"
        except ValueError as exc:
            assert "one binding" in str(exc)
            return "rejected"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(bind, targets)) == ["bound", "rejected"]
    with connection(db) as conn, conn.session_scope() as s:
        assert ExternalReferenceService(s).resolve(source_target).euid == identity


def test_cli_api_writes_and_read_only_counts(db, tmp_path):
    import json
    from dataclasses import asdict

    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient

    from daylily_tapdb.gui.integrity import integrity_router
    from daylily_tapdb.web.runtime import dispose_all_runtime_engines

    target = {
        "target_type": "opaque",
        "namespace": "qualification",
        "kind": "tube",
        "value": str(uuid4()),
        "scope": "public_global",
    }

    async def authenticated():
        return {
            "username": "qualification",
            "actor_issuer": "qualification",
            "actor_subject": "human-api",
            "role": "admin",
        }

    api = FastAPI()
    api.include_router(
        integrity_router(
            config_path=str(db["config_path"]),
            require_user=authenticated,
            require_admin=authenticated,
        )
    )
    with TestClient(api) as client:
        response = client.post("/api/integrity/write/register", json=target)
        assert response.status_code == 200, response.text
        identity = response.json()["reference"]["euid"]
        with connection(db) as conn, conn.session_scope() as s:
            before = s.execute(
                text(
                    "SELECT (SELECT count(*) FROM generic_instance),(SELECT count(*) FROM generic_instance_lineage),(SELECT count(*) FROM audit_log)"
                )
            ).one()
        boundary = client.post("/api/integrity/read/boundary", json={}).json()[
            "boundary"
        ]
        result = client.post(
            "/api/integrity/read/graph-at",
            json={"seeds": [identity], "boundary": boundary},
        )
        assert result.status_code == 200, result.text
        assert result.json()["nodes"][0]["euid"] == identity
        with connection(db) as conn, conn.session_scope() as s:
            after = s.execute(
                text(
                    "SELECT (SELECT count(*) FROM generic_instance),(SELECT count(*) FROM generic_instance_lineage),(SELECT count(*) FROM audit_log)"
                )
            ).one()
            assert before == after
            audit = query_audit_trail(s, euid=identity)[0]
            assert audit.attribution["actor_subject"] == "human-api"
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps(target))
    attr = tmp_path / "attribution.json"
    attr.write_text(json.dumps(asdict(context())))
    import subprocess
    import sys

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "daylily_tapdb.cli",
            "--config",
            str(db["config_path"]),
            "--attribution",
            str(attr),
            "references",
            "register",
            "--payload",
            str(payload),
            "--apply",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["reference"]["euid"] == identity

    async def no_admin():
        raise HTTPException(403, "Admin required")

    denied = FastAPI()
    denied.include_router(
        integrity_router(
            config_path=str(db["config_path"]),
            require_user=authenticated,
            require_admin=no_admin,
        )
    )
    with TestClient(denied) as client:
        assert (
            client.post("/api/integrity/write/register", json=target).status_code == 403
        )
    dispose_all_runtime_engines()


def test_runtime_cannot_disable_protections_or_truncate_domain(db):
    for command in [
        "ALTER TABLE audit_log DISABLE TRIGGER ALL",
        "TRUNCATE generic_instance CASCADE",
    ]:
        with connection(db) as conn:
            with pytest.raises(DBAPIError):
                with conn.session_scope(commit=True) as s:
                    s.execute(text(command))


def test_catalog_drift_rejects_disabled_audit_trigger(db, tmp_path):
    from daylily_tapdb.cli.db_config import get_db_config
    from daylily_tapdb.runtime_principal import (
        build_runtime_principal_binding_plan,
        operator_session,
    )

    cfg = get_db_config(config_path=str(db["config_path"]))
    # Deliberate catalog corruption stays inside an uncommitted fixture transaction.
    with operator_session(cfg) as conn:
        with pytest.raises(Exception, match="trigger|Trigger"):
            with conn.begin():
                conn.exec_driver_sql(
                    f'ALTER TABLE "{cfg["schema_name"]}".audit_log DISABLE TRIGGER tapdb_audit_no_mutation'
                )
                build_runtime_principal_binding_plan(conn, cfg)


def test_attribution_envelope_and_malformed_boundary_fail_explicitly(db):
    import base64
    import json
    from dataclasses import asdict

    from daylily_tapdb.history import HistoryError, HistoryService

    for fields in [
        {"version": True},
        {"actor_subject": 123},
        {"service_identity": " x "},
        {"actor_kind": "unknown"},
    ]:
        with pytest.raises(ValueError):
            Attribution(**{**asdict(context()), **fields})
    with connection(db) as conn, conn.session_scope() as s:
        with pytest.raises(HistoryError):
            HistoryService(s)._boundary(
                base64.urlsafe_b64encode(json.dumps([]).encode()).decode()
            )


def test_correction_receipts_cannot_be_rewritten(db):
    from daylily_tapdb.models.instance import generic_instance

    with connection(db) as conn:
        with pytest.raises(DBAPIError, match="immutable"):
            with conn.session_scope(commit=True) as s:
                receipt = (
                    s.query(generic_instance)
                    .filter_by(category="governance", type="correction_receipt")
                    .first()
                )
                assert receipt is not None
                receipt.name = "attempted receipt rewrite"


def test_read_only_audit_pagination_and_attribution_filter(db):
    attr = context("page actor")
    with connection(db, attr) as conn, conn.session_scope(commit=True) as s:
        identity = create(s, "page one").euid
        for i in range(3):
            obj = (
                s.query(
                    __import__(
                        "daylily_tapdb.models.instance", fromlist=["generic_instance"]
                    ).generic_instance
                )
                .filter_by(euid=identity)
                .one()
            )
            obj.name = "revision " + str(i)
            s.flush()
    with connection(db) as conn, conn.session_scope() as s:
        first = query_audit_trail(
            s,
            euid=identity,
            actor_issuer=attr.actor_issuer,
            actor_subject=attr.actor_subject,
            order="asc",
            limit=2,
        )
        second = query_audit_trail(
            s,
            euid=identity,
            order="asc",
            cursor=(first[-1].changed_at, first[-1].audit_uid),
            limit=2,
        )
        assert [r.revision for r in first + second] == [1, 2, 3, 4]
        assert len(query_audit_trail(s, euid=identity, revision=2)) == 1


def test_host_identity_is_not_inferred_from_foreign_uid(db):
    from types import SimpleNamespace

    from daylily_tapdb.cli.db_config import get_db_config
    from daylily_tapdb.gui.integrity import authenticated_attribution
    from daylily_tapdb.web.bridge import normalize_host_user

    conn = SimpleNamespace(
        _bundle=SimpleNamespace(cfg=get_db_config(config_path=str(db["config_path"])))
    )
    user = normalize_host_user(
        {"uid": 17, "username": "external human", "role": "admin"}
    )
    with pytest.raises(ValueError, match="explicit actor"):
        authenticated_attribution(user, conn)
    user = normalize_host_user(
        {
            "uid": 17,
            "username": "external human",
            "role": "admin",
            "actor_issuer": "trusted-host",
            "actor_subject": "not-a-uuid",
            "actor_kind": "human",
        }
    )
    attr = authenticated_attribution(user, conn)
    assert attr.actor_subject == "not-a-uuid" and attr.actor_issuer == "trusted-host"


def test_reference_reconcile_retains_identity_and_authority(db):
    from datetime import UTC, datetime

    from daylily_tapdb.external_references import (
        ExternalIdentifierTarget,
        ExternalLinkSpec,
        ExternalReferenceService,
    )
    from daylily_tapdb.revisions import RevisionConflict

    targets = [
        ExternalIdentifierTarget(
            namespace="qualification",
            kind="tube",
            value=str(uuid4()),
            scope="public_global",
        )
        for _ in range(2)
    ]
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        source = create(s)
        s.refresh(source)
        svc = ExternalReferenceService(s)
        spec = ExternalLinkSpec(
            targets[0], "contains", "tapdb-test", datetime.now(UTC), "fixture"
        )
        first = svc.attach(
            source, spec, expected_source_revision=source.record_revision
        )
        s.refresh(first.lineage)
        old_id = first.lineage.euid
        old_ref = first.reference.euid
        desired = ExternalLinkSpec(
            targets[1], "contains", "tapdb-test", datetime.now(UTC), "fixture"
        )
        outcomes = svc.reconcile(
            source,
            "tapdb-test",
            [desired],
            expected_source_revision=source.record_revision,
            expected_lineage_revisions={old_id: first.lineage.record_revision},
            deactivated_at=datetime.now(UTC),
            deactivation_provenance="replace association",
        )
        assert sorted(o.status for o in outcomes) == ["created", "deactivated"]
        assert svc.resolve(targets[0]).euid == old_ref
        assert first.lineage.is_deleted
        with pytest.raises(RevisionConflict):
            svc.reconcile(
                source,
                "tapdb-test",
                [],
                expected_source_revision=source.record_revision,
                expected_lineage_revisions={},
                deactivated_at=datetime.now(UTC),
                deactivation_provenance="stale set",
            )


def test_annotation_authority_and_revision_are_enforced(db):
    from dataclasses import replace

    from daylily_tapdb.external_references import (
        ExternalIdentifierTarget,
        ExternalReferenceService,
    )
    from daylily_tapdb.models.instance import generic_instance
    from daylily_tapdb.revisions import RevisionConflict

    target = ExternalIdentifierTarget(
        namespace="qualification",
        kind="tube",
        value=str(uuid4()),
        scope="public_global",
    )
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        svc = ExternalReferenceService(s)
        ref = svc.register(target)
        ann = svc.annotate(
            ref, authority="tapdb-test", key="display", data={"label": "a"}
        )
        s.refresh(ann)
        rev = ann.record_revision
        ann_id = ann.euid
        svc.annotate(
            ref,
            authority="tapdb-test",
            key="display",
            data={"label": "b"},
            expected_revision=rev,
        )
        with pytest.raises(RevisionConflict):
            svc.annotate(
                ref,
                authority="tapdb-test",
                key="display",
                data={"label": "c"},
                expected_revision=rev,
            )
    with connection(
        db, replace(context(), service_identity="different-service")
    ) as conn:
        with pytest.raises(DBAPIError, match="owning authority"):
            with conn.session_scope(commit=True) as s:
                ann = s.query(generic_instance).filter_by(euid=ann_id).one()
                ann.json_addl = {
                    **ann.json_addl,
                    "properties": {
                        **ann.json_addl["properties"],
                        "data": {"label": "unauthorized"},
                    },
                }


def test_historical_missing_seed_is_not_claimed_complete(db):
    from daylily_tapdb.history import HistoryService

    with connection(db) as conn, conn.session_scope() as s:
        svc = HistoryService(s)
        token = svc.capture_boundary()
        result = svc.graph_at(["unpersisted-illustrative-alias"], boundary=token)
        assert not result["complete"] and result["missing_seeds"] == [
            "unpersisted-illustrative-alias"
        ]


def test_authenticated_api_correction_and_conflict_parity(db):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from daylily_tapdb.gui.integrity import integrity_router
    from daylily_tapdb.web.runtime import dispose_all_runtime_engines

    async def actor():
        return {
            "username": "correction-human",
            "actor_issuer": "qualification",
            "actor_subject": "human-corrector",
            "role": "admin",
        }

    validators = {"daylily-tapdb": lambda session, obj, fields: None}
    api = FastAPI()
    api.include_router(
        integrity_router(
            config_path=str(db["config_path"]),
            require_user=actor,
            require_admin=actor,
            owner_validators=validators,
        )
    )
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        identity = create(s, "before API correction").euid
    with TestClient(api) as client:
        response = client.post(
            "/api/integrity/read/plan-correction",
            json={
                "changes": [
                    {
                        "euid": identity,
                        "record_type": "instance",
                        "fields": {"name": "after API correction"},
                    }
                ],
                "operation_id": str(uuid4()),
                "reason": "qualified correction",
            },
        )
        assert response.status_code == 200, response.text
        plan = response.json()
        first = client.post("/api/integrity/write/apply-correction", json=plan)
        assert first.status_code == 200, first.text
        again = client.post("/api/integrity/write/apply-correction", json=plan)
        assert again.status_code == 200, again.text
        assert first.json()["euid"] == again.json()["euid"] and again.json()["replayed"]
        with connection(db) as conn, conn.session_scope() as s:
            rows = query_audit_trail(s, euid=identity, order="asc")
            assert (
                len(rows) == 2
                and rows[-1].attribution["actor_subject"] == "human-corrector"
            )
    dispose_all_runtime_engines()


def test_offline_reads_do_not_load_correction_plugins(db, monkeypatch):
    from daylily_tapdb import owner_validation
    from daylily_tapdb.history import HistoryService
    from daylily_tapdb.services.integrity_operations import execute_integrity_operation

    def unavailable(*args, **kwargs):
        raise RuntimeError("unrelated owner plugin must not be loaded")

    monkeypatch.setattr(owner_validation, "load_owner_validators", unavailable)
    with connection(db) as conn, conn.session_scope() as s:
        svc = HistoryService(s)
        token = svc.capture_boundary()
        assert not svc.graph_at(["illustrative-alias"], boundary=token)["complete"]
        assert execute_integrity_operation(
            s,
            "resolve",
            {
                "target_type": "opaque",
                "namespace": "qualification",
                "kind": "tube",
                "value": str(uuid4()),
                "scope": "public_global",
            },
        ) == {"reference": None}


def test_lineage_correction_rejects_intervening_endpoint_change(db):
    from dataclasses import replace
    from datetime import UTC, datetime

    from daylily_tapdb.external_references import (
        ExternalIdentifierTarget,
        ExternalLinkSpec,
        ExternalReferenceService,
    )
    from daylily_tapdb.history import HistoryService
    from daylily_tapdb.models.instance import generic_instance
    from daylily_tapdb.revisions import RevisionConflict

    target = ExternalIdentifierTarget(
        namespace="qualification",
        kind="tube",
        value=str(uuid4()),
        scope="public_global",
    )
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        source = create(s)
        source_id = source.euid
        result = ExternalReferenceService(s).attach(
            source,
            ExternalLinkSpec(
                target, "participates", "tapdb-test", datetime.now(UTC), "qualified"
            ),
            expected_source_revision=1,
        )
        edge_id = result.lineage.euid
    attr = replace(context(), correction_reason="endpoint concurrency qualification")
    with connection(db) as conn, conn.session_scope() as s:
        plan = HistoryService(s).plan_correction(
            [
                {
                    "euid": edge_id,
                    "record_type": "lineage",
                    "fields": {"name": "corrected display"},
                }
            ],
            operation_id=attr.operation_id,
            reason=attr.correction_reason,
        )
        assert len(plan["dependencies"]) == 2
    with connection(db) as conn, conn.session_scope(commit=True) as s:
        s.query(generic_instance).filter_by(
            euid=source_id
        ).one().name = "intervening change"
    with connection(db, attr) as conn:
        with pytest.raises(RevisionConflict):
            with conn.session_scope(commit=True) as s:
                HistoryService(
                    s, owner_validators={"daylily-tapdb": lambda *args: None}
                ).apply_correction(plan)


def test_integrity_targets_preserve_the_declared_tenant_and_identity(db):
    from daylily_tapdb.services.integrity_operations import target_from_payload

    with connection(db) as conn, conn.session_scope(commit=True) as session:
        euid = create(session).euid

    tenant = uuid4()
    remote = {
        "target_type": "tapdb_object",
        "target_service_id": "tapdb-test",
        "target_object_euid": euid,
        "target_euid_spec_version": "1.0.1",
        "target_tenant_id": str(tenant),
    }
    opaque = {
        "target_type": "opaque",
        "namespace": "qualification",
        "kind": "tube",
        "value": str(uuid4()),
        "scope": "tenant",
        "tenant_id": str(tenant),
    }
    target = target_from_payload(remote)
    assert target.target_object_euid == euid
    assert target.target_tenant_id == tenant
    assert target_from_payload(opaque).tenant_id == tenant
    for payload, field in ((remote, "target_tenant_id"), (opaque, "tenant_id")):
        for invalid in (False, 1, [], {}, "", tenant.hex):
            with pytest.raises(ValueError, match=f"{field} must be a canonical UUID"):
                target_from_payload({**payload, field: invalid})
    with pytest.raises(ValueError, match="target_type"):
        target_from_payload({**remote, "target_type": "unknown"})


def test_integrity_operations_return_reusable_revisions_and_paged_history(db):
    from datetime import UTC, datetime, timedelta

    from daylily_tapdb.services.integrity_operations import execute_integrity_operation

    target = {
        "target_type": "opaque",
        "namespace": "qualification",
        "kind": "tube",
        "value": str(uuid4()),
        "scope": "public_global",
    }
    with connection(db) as conn, conn.session_scope(commit=True) as session:
        source = create(session)
        ref = execute_integrity_operation(session, "register", target)["reference"]
        annotation = execute_integrity_operation(
            session,
            "annotate",
            {
                "source_euid": ref["euid"],
                "authority": "tapdb-test",
                "key": "display",
                "data": {"name": "tube"},
            },
        )
        assert annotation["annotation"]["euid"] != ref["euid"]
        link = {
            "source_euid": source.euid,
            "expected_revision": source.record_revision,
            "assertion_authority": "tapdb-test",
        }
        assertion = {
            "target": target,
            "relationship_type": "contains",
            "asserted_at": datetime.now(UTC).isoformat(),
            "assertion_provenance": "qualification",
        }
        attached = execute_integrity_operation(session, "attach", {**link, **assertion})
        assert attached["reference"] == ref
        edge = attached["lineage"]
        assert attached["status"] == "created" and not edge["is_deleted"]
    with connection(db) as conn, conn.session_scope() as session:
        info = execute_integrity_operation(session, "status", {})
        assert any(epoch["active"] for epoch in info["epochs"])
        snapshot = execute_integrity_operation(session, "boundary", {})
    with connection(db) as conn, conn.session_scope(commit=True) as session:
        retirement = {
            "deactivated_at": datetime.now(UTC).isoformat(),
            "deactivation_provenance": "reassign",
        }
        detached = execute_integrity_operation(
            session,
            "detach",
            {
                **link,
                **retirement,
                "target": target,
                "relationship_type": assertion["relationship_type"],
                "expected_lineage_revision": edge["record_revision"],
            },
        )
        assert detached["status"] == "deactivated"
        assert detached["lineage"]["record_revision"] == edge["record_revision"] + 1
        assert detached["lineage"]["is_deleted"]
        new_target = {**target, "value": str(uuid4())}
        results = execute_integrity_operation(
            session,
            "reconcile",
            {
                **link,
                **retirement,
                "desired": [{**assertion, "target": new_target}],
                "expected_lineage_revisions": {},
            },
        )["results"]
        assert [row["status"] for row in results] == ["created"]
        assert results[0]["reference"]["euid"] != ref["euid"]
    with connection(db) as conn, conn.session_scope() as session:
        old = execute_integrity_operation(
            session,
            "object-at",
            {**snapshot, "euid": edge["euid"], "record_type": "lineage"},
        )
        assert not old["state"]["is_deleted"]
        graph = execute_integrity_operation(
            session, "graph-at", {**snapshot, "seeds": [link["source_euid"]]}
        )
        assert edge["euid"] in {item["state"]["euid"] for item in graph["edges"]}
        page = {"euid": edge["euid"], "limit": 1, "order": "asc"}
        first = execute_integrity_operation(session, "audit", page)["entries"][0]
        start = first["changed_at"].isoformat()
        later = execute_integrity_operation(
            session,
            "audit",
            {
                **page,
                "since": start,
                "until": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
                "cursor": [start, first["audit_uid"]],
            },
        )["entries"]
        assert [row["revision"] for row in later] == [edge["record_revision"] + 1]
        with pytest.raises(ValueError, match="audit cursor"):
            execute_integrity_operation(session, "audit", {**page, "cursor": [start]})
        with pytest.raises(ValueError, match="unknown integrity operation"):
            execute_integrity_operation(session, "delete", {})
