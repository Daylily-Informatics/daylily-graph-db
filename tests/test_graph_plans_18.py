"""Equivalence and fetch counts under the scoped PostgreSQL runtime."""

from datetime import UTC, datetime

import pytest

from daylily_tapdb import debug_timing
from daylily_tapdb.external_references import (
    ExternalIdentifierTarget,
    ExternalReferenceService,
)
from daylily_tapdb.factory import InstanceFactory
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.services.graph_payloads import (
    GraphLineageReader,
    build_graph_v2_payload,
)
from daylily_tapdb.templates.manager import TemplateManager
from tests.test_external_references_v10 import _spec
from tests.test_integrity_v11 import connection, create
from tests.test_integrity_v11 import db as db


def test_reader_strategy_requires_explicit_values():
    with pytest.raises(ValueError, match="endpoint_strategy"):
        GraphLineageReader(None, endpoint_strategy="other")
    with pytest.raises(ValueError, match="reuse_edges"):
        GraphLineageReader(None, reuse_edges="true")


@pytest.fixture(scope="module")
def graph_keys(db):
    factory = InstanceFactory(TemplateManager(), domain_code="Z")
    with connection(db) as conn, conn.session_scope(commit=True) as session:
        root, middle, leaf, sibling, *children = [
            create(session, name)
            for name in ["root", "middle", "leaf", "sibling", "a", "b", "c", "d"]
        ]
        for parent, child in [
            (root, middle),
            (root, sibling),
            (middle, leaf),
            (sibling, leaf),
            *((middle, row) for row in children),
            (children[1], children[2]),
            (children[2], root),
        ]:
            factory.link_instances(session, parent, child, "derived_from")
        target = ExternalIdentifierTarget(
            namespace="pmid", kind="article", value="34343434", scope="public_global"
        )
        ExternalReferenceService(session).attach(
            leaf, _spec(target), expected_source_revision=leaf.record_revision
        )
        return root.euid, leaf.euid


def _read(db, key, *, depth=8, max_nodes=30, max_edges=100, **options):
    with (
        debug_timing() as trace,
        connection(db) as conn,
        conn.session_scope(read_snapshot=True) as session,
    ):
        root = session.query(generic_instance).filter_by(euid=key).one()
        reader = GraphLineageReader(session, **options)
        reader.batch_size = 2
        payload = build_graph_v2_payload(
            root,
            record_type="instance",
            service_id="catalog",
            snapshot_at=datetime(2026, 1, 1, tzinfo=UTC),
            depth=depth,
            max_nodes=max_nodes,
            max_edges=max_edges,
            lineage_reader=reader,
            include_revisions=True,
        )
        return payload, reader, trace.report()


@pytest.mark.parametrize(
    "limits",
    [{}, {"depth": 2}, {"max_nodes": 4}, {"max_edges": 3}],
)
def test_same_snapshot_projection_for_mixed_direction_pages(db, graph_keys, limits):
    root, _ = graph_keys
    baseline, control, _ = _read(db, root, **limits)
    assert control.endpoint_strategy == "joined" and control.reused_rows == 0
    for strategy, reuse in [("joined", True), ("selectin", False), ("selectin", True)]:
        payload, reader, phases = _read(
            db, root, endpoint_strategy=strategy, reuse_edges=reuse, **limits
        )
        assert payload == baseline
        assert {"graph.hash", "graph.encode", "graph.revision"} <= phases.keys()
        if not limits and reuse:
            assert reader.reused_rows > 0
            assert reader.page_rows < control.page_rows
        if not reuse:
            assert reader.page_rows == control.page_rows


def test_reference_beyond_depth_keeps_its_assertion(db, graph_keys):
    _, leaf = graph_keys
    baseline, _, _ = _read(db, leaf, depth=0)
    actual, reader, _ = _read(
        db, leaf, depth=0, endpoint_strategy="selectin", reuse_edges=True
    )
    assert actual == baseline
    assert actual["elements"]["nodes"][0]["data"]["external_identifiers"]
    assert reader.reference_rows == reader.reference_parents == 1
