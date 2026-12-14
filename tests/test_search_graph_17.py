"""Native, scoped search and DAG regression cases."""

import pytest
import typer
from sqlalchemy import event
from sqlalchemy.dialects.postgresql import dialect

from daylily_tapdb.cli import db as db_cli
from daylily_tapdb.cli.search_index import search_index
from daylily_tapdb.factory import InstanceFactory
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.services.graph_payloads import (
    DagV2GraphContractError,
    GraphLineageReader,
    build_graph_v2_payload,
)
from daylily_tapdb.services.object_search import _candidate_expression, search_objects
from daylily_tapdb.templates.manager import TemplateManager
from daylily_tapdb.timing import debug_timing
from tests.test_integrity_v11 import connection, create
from tests.test_integrity_v11 import db as db


def test_operator_search_index(monkeypatch):
    monkeypatch.setattr(db_cli, "_get_schema_name", lambda _: "isolated")
    calls = []
    monkeypatch.setattr(
        db_cli,
        "_apply_operator_bundle",
        lambda env, sql: (calls.append(sql) is None, ""),
    )
    for kind in ["instance", "template", "lineage"]:
        search_index(kind, "extensions")
    assert calls == []
    for kind, ext in [("all", "public"), ("instance", ""), ("instance", "untrusted;")]:
        with pytest.raises(typer.BadParameter):
            search_index(kind, ext, apply=True)
    search_index("instance", "extensions", apply=True)
    search_index("lineage", "extensions", apply=True)
    expression = str(
        _candidate_expression(generic_instance).compile(
            dialect=dialect(),
            compile_kwargs={"include_table": False, "literal_binds": True},
        )
    )
    assert (
        f'(({expression}) "extensions".gin_trgm_ops) WHERE is_deleted IS FALSE'
        in calls[0]
    )
    assert '"isolated".generic_instance ' in calls[0]
    assert "relationship_type" in calls[1]
    monkeypatch.setattr(
        db_cli, "_apply_operator_bundle", lambda env, sql: (False, "extension absent")
    )
    with pytest.raises(typer.Exit):
        search_index("instance", "extensions", apply=True)


def test_scoped_projection_and_graph_pages(db):
    names = ["spectrum 100%_end", "SpectruM finish", "spectrum final", "spectrum last"]
    factory = InstanceFactory(TemplateManager(), domain_code="Z")
    with connection(db) as conn, conn.session_scope(commit=True) as session:
        root = create(session, "Root marker")
        children = [create(session, name) for name in names]
        keys = [row.euid for row in children]
        root_key = root.euid
        for child in children:
            factory.link_instances(session, root, child, "derived_from")
    with connection(db) as conn, conn.session_scope() as session:

        def search(**kwargs):
            return search_objects(
                session, record_type="instance", service_name="catalog", **kwargs
            )

        statements = []

        @event.listens_for(session.connection(), "before_cursor_execute")
        def collect(_conn, _cursor, statement, *_args):
            statements.append(statement)

        with debug_timing() as trace:
            first = search(q="SPECTRUM", limit=2)
            second = search(q="SPECTRUM", cursor=first["page"]["next_cursor"], limit=2)
            assert [x["euid"] for x in first["items"] + second["items"]] == keys
            assert second["page"]["next_cursor"] is None
            assert " || " in statements[-1] and "CASE" not in statements[-1]
            assert search(q=r"100\%\_end")["items"][0]["euid"] == keys[0]
            assert " || " not in statements[-1]
            assert not search(q="lastmessage")["items"]
            assert search(euid=keys[0])["items"] == first["items"][:1]
            assert (
                "json_addl" not in statements[-1]
                and "polymorphic_discriminator" not in statements[-1]
            )
            assert not session.identity_map
        assert {
            "search.objects",
            "search.candidate",
            "search.load",
            "search.format",
        } <= trace.report().keys()
        root = session.query(generic_instance).filter_by(euid=root_key).one()
        args = dict(record_type="instance", service_id="catalog", depth=1, max_nodes=5)
        reader = GraphLineageReader(session)
        reader.batch_size = 2
        statements.clear()
        with debug_timing() as trace:
            page = build_graph_v2_payload(root, lineage_reader=reader, **args)
        assert {
            "graph.build",
            "graph.prefetch",
            "graph.page",
            "graph.references",
            "graph.hydrate",
            "graph.nodes",
            "graph.edges",
            "graph.materialize",
            "graph.revision",
        } <= trace.report().keys()
        assert len(page["elements"]["nodes"]) == 5
        assert len(page["elements"]["edges"]) == 4
        assert any("unnest(" in stmt for stmt in statements)
        assert not any("generic_template" in stmt for stmt in statements)
        unpaged = build_graph_v2_payload(
            root, lineage_reader=GraphLineageReader(session), **args
        )
        assert unpaged["meta"]["graph_revision"] == page["meta"]["graph_revision"]
        assert page["elements"] == unpaged["elements"]
        capped = build_graph_v2_payload(
            root,
            record_type="instance",
            service_id="catalog",
            depth=1,
            max_nodes=3,
            lineage_reader=GraphLineageReader(session),
        )
        assert "max_nodes" in capped["meta"]["truncation_reason"]
        assert len(capped["elements"]["nodes"]) == 3
        with pytest.raises(DagV2GraphContractError, match="inaccessible"):
            reader.materialize([generic_instance(uid=-1)], [])


def test_search_index_operator_and_runtime(db):
    from sqlalchemy import create_engine
    from typer.testing import CliRunner

    from daylily_tapdb.cli import app

    # PostgreSQL source-only builds may omit contrib altogether. Exercise
    # the operator error in that case, and real GIN creation where available.
    engine = create_engine(db["operator_dsn"])
    try:
        with engine.begin() as owner:
            available = owner.exec_driver_sql(
                "SELECT 1 FROM pg_available_extensions WHERE name='pg_trgm'"
            ).scalar()
            if available:
                owner.exec_driver_sql("CREATE SCHEMA extensions")
                owner.exec_driver_sql("CREATE EXTENSION pg_trgm WITH SCHEMA extensions")
    finally:
        engine.dispose()

    args = [
        "db",
        "schema",
        "search-index",
        "--extension-schema",
        "extensions",
        "--record-type",
        "instance",
    ]
    runner = CliRunner()
    preview = runner.invoke(app, args)
    assert preview.exit_code == 0 and "gin_trgm_ops" in preview.output, preview.output
    install = runner.invoke(app, [*args, "--apply"])
    if not available:
        assert (
            install.exit_code == 1 and "Search index creation failed" in install.output
        ), install.output
        return
    assert install.exit_code == 0, install.output
    with connection(db) as conn, conn.session_scope() as session:
        key = create(session, "Indexed-mixed-case").euid
        result = search_objects(
            session,
            service_name="catalog",
            record_type="instance",
            q="indexed-mIXed-CASE",
        )
        assert [x["euid"] for x in result["items"]] == [key]


def test_graph_xrf_root_and_completed_page(db):
    from daylily_tapdb.external_references import (
        ExternalIdentifierTarget,
        ExternalReferenceService,
    )
    from tests.test_external_references_v10 import _spec

    with connection(db) as conn, conn.session_scope(commit=True) as session:
        source = create(session, "Typed source")
        target = ExternalIdentifierTarget(
            namespace="pmid", kind="article", value="34343434", scope="public_global"
        )
        outcome = ExternalReferenceService(session).attach(
            source, _spec(target), expected_source_revision=source.record_revision
        )
        source_key, target_key = source.euid, outcome.reference.euid
    with connection(db) as conn, conn.session_scope() as session:

        def read(key, depth):
            session.expire_all()
            obj = session.query(generic_instance).filter_by(euid=key).one()
            return build_graph_v2_payload(
                obj,
                record_type="instance",
                service_id="catalog",
                depth=depth,
                max_nodes=2,
                lineage_reader=GraphLineageReader(session),
            )

        rendered = read(source_key, 1)
        nodes = {n["data"]["euid"]: n["data"] for n in rendered["elements"]["nodes"]}
        assert nodes[source_key]["external_identifiers"][0]["value"] == target.value
        assert len(rendered["elements"]["edges"]) == 1
        standalone = read(target_key, 0)
        assert standalone["elements"]["nodes"] == [{"data": nodes[target_key]}]
