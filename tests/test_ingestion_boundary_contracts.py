"""Ingestion boundaries exercised without a runtime connection."""

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from daylily_tapdb.ingestion import profiles, service, templates, write
from daylily_tapdb.ingestion.contracts import (
    IngestionError,
    SourceSpec,
    path_parts,
    source_schema,
)
from daylily_tapdb.ingestion.readers import read_records
from daylily_tapdb.revisions import RevisionConflict


def source(kind="json", **read):
    return SourceSpec.from_json_addl(
        {
            "properties": {
                "source_type": kind,
                "connection_key": "feed",
                "read": {"record_key": ["id"], **read},
                "mappings": [
                    {
                        "name": "catalog",
                        "template_code": "set/generic/generic/1.0/",
                        "on_change": "update_with_history",
                        "fields": {"identifier": {"from": "id", "cast": "string"}},
                    }
                ],
            }
        }
    )


@pytest.mark.parametrize(
    "path, message",
    [
        ("$", "expected a field path"),
        ("$.records[01]", "invalid field path"),
        (r'["bad\q"]', "invalid quoted field name"),
    ],
)
def test_reject_invalid_paths(path, message):
    with pytest.raises(IngestionError, match=message):
        path_parts(path)


@pytest.mark.parametrize(
    "kind, read, selector",
    [
        ("sqlite", {"selector": "all_rows"}, "all_rows"),
        ("json", {"items": "$.rows[*]"}, "$.rows[*]"),
        (
            "html",
            {"encoding": "utf8", "rows": "tr", "columns": {"id": {"selector": "td"}}},
            "tr",
        ),
        (
            "csv",
            {
                "encoding": "utf8",
                "delimiter": ",",
                "doublequote": True,
                "quotechar": '"',
                "escapechar": None,
            },
            "feed",
        ),
    ],
)
def test_source_specific_selector(kind, read, selector):
    assert source(kind, **read).selector == selector


def test_reject_invalid_source_envelope_and_unknown_type():
    with pytest.raises(IngestionError, match="properties must be an object"):
        SourceSpec.from_json_addl({"properties": []})
    with pytest.raises(IngestionError, match="unsupported source type"):
        source_schema("unknown")
    with pytest.raises(IngestionError, match="unknown input type"):
        templates.source_template("unknown")


@pytest.mark.parametrize(
    "read, message",
    [
        ({"items": "rows"}, "document root"),
        ({"items": "$", "record_key": ["id", "$.id"]}, "duplicate record key"),
    ],
)
def test_read_contract_errors(read, message):
    with pytest.raises(IngestionError, match=message):
        source(**read)


def test_lineage_inherits_protection_from_managed_child():
    child = SimpleNamespace(
        category="integration", version="1.0", type="source", subtype="json"
    )
    edge = SimpleNamespace(
        parent_instance_uid=1, parent_instance=object(), child_instance=child
    )
    assert templates.protected(child)
    assert templates.protected(edge)
    child.version = "2.0"
    assert not templates.protected(edge)


def test_query_permissions_require_exact_public_binds():
    query = profiles.SQLQuery("approved", frozenset({"id"}), {"id": 1})
    with pytest.raises(IngestionError, match="approved SQL query"):
        query.bind({"id": 2})
    mongo = profiles.MongoQuery("items", {}, {"id": "_id"}, frozenset({"id"}))
    with pytest.raises(IngestionError, match="approved MongoDB filter"):
        mongo.bind({})
    bson = pytest.importorskip("bson")
    with pytest.raises(IngestionError, match="ObjectId"):
        mongo.bind({"id": "invalid"})
    oid = "0123456789abcdef01234567"
    assert mongo.bind({"id": oid}) == {
        "$and": [{}, {"_id": {"$eq": bson.ObjectId(oid)}}]
    }


def test_reject_relative_paths_before_transport():
    with pytest.raises(IngestionError, match="local source path must be absolute"):
        profiles.FileProfile.local("json", Path("data"))
    with pytest.raises(IngestionError, match="absolute executable"):
        profiles.RcloneFile(Path("rclone"), Path("cfg"), "store", "file").open_binary()
    db = profiles.SQLiteProfile(Path("db"), {"rows": profiles.SQLQuery("approved")})
    with pytest.raises(IngestionError, match="SQLite source path must be absolute"):
        list(
            read_records(
                source("sqlite", selector="rows"), profiles.SourceRegistry({"feed": db})
            )
        )


def test_source_registry_denies_missing_or_mismatched_profile(tmp_path):
    spec = source(items="$")
    with pytest.raises(IngestionError, match="no authorized source"):
        profiles.SourceRegistry({}).resolve(spec)
    path = tmp_path / "feed.json"
    path.write_bytes(b'{"id":"M-1"}')
    with pytest.raises(IngestionError, match="does not match"):
        profiles.SourceRegistry(
            {"feed": profiles.FileProfile.local("csv", path)}
        ).resolve(spec)
    registry = profiles.SourceRegistry(
        {"feed": profiles.FileProfile.local("json", path)}
    )
    (row,) = read_records(spec, registry)
    assert row.values == {"id": "M-1"}


@pytest.mark.parametrize(
    "raw, message",
    [
        (b"NaN", "nonfinite"),
        (b"[]", "must select one object"),
        (b"{", "invalid JSON at line 1, column 2"),
        (b"\xff", "encoding unavailable"),
    ],
)
def test_invalid_json_diagnostics(raw, message):
    profile = profiles.FileProfile("json", lambda: BytesIO(raw))
    with pytest.raises(IngestionError, match=message):
        list(
            read_records(source(items="$"), profiles.SourceRegistry({"feed": profile}))
        )


def test_edit_cannot_change_source_or_key():
    old = source(items="$")
    with pytest.raises(RevisionConflict, match="source or key"):
        service._validate_edit(old, source(items="$", record_key=["other"]))


def test_schema_authorization_precedes_access():
    authorize = Mock(return_value=True)
    scope = write.ImportScope(uuid4(), "Z", "owner", "issuer", "actor", authorize)
    api = service.IngestionService(scope=scope, session_for=Mock(), registry_for=Mock())
    assert api.schema("json")["template"] == "integration/source/json/1.0/"
    authorize.assert_called_once_with("schema", {"source_type": "json"})
    authorize.return_value = False
    with pytest.raises(PermissionError, match="not permitted"):
        api.schema("unknown")


def test_binding_requires_existing_adapter_with_matching_template():
    writer = Mock()
    query = writer.query.return_value.filter_by.return_value
    query.one_or_none.return_value = None
    with pytest.raises(LookupError, match="adapter is unavailable"):
        service._binding(writer, "M-1")
    query.one_or_none.return_value = SimpleNamespace(
        subtype="csv",
        json_addl={"properties": source(items="$").model_dump(by_alias=True)},
    )
    with pytest.raises(IngestionError, match="installed template disagree"):
        service._binding(writer, "M-1")


def test_writer_rejects_wrong_tenant():
    scope = write.ImportScope(uuid4(), "Z", "owner", "issuer", "actor", Mock())
    session = Mock()
    session.execute.return_value.one.return_value = ("Z", "owner", uuid4())
    with pytest.raises(PermissionError, match="active session"):
        write.ImportWriter(session, scope)


@pytest.mark.parametrize(
    "template, error",
    [
        (None, IngestionError),
        (SimpleNamespace(bstatus="active", is_singleton=True), IngestionError),
        (
            SimpleNamespace(
                bstatus="active", is_singleton=False, issuer_app_code="other"
            ),
            PermissionError,
        ),
    ],
)
def test_write_target_must_be_active_nonsingleton_and_owned(template, error):
    writer = Mock()
    writer.scope.owner = "owner"
    writer.factory.template_manager.get_template.return_value = template
    with pytest.raises(error):
        write.ImportWriter.writable_template(writer, "set/generic/generic/1.0/")


def test_noop_json_does_not_mark_dirty(monkeypatch):
    mark = Mock()
    monkeypatch.setattr(write, "flag_modified", mark)
    obj = SimpleNamespace(json_addl={"data": [1, True]})
    write.replace_json(Mock(), obj, {"data": [1.0, True]}, expected_revision=1)
    mark.assert_not_called()


def test_replay_requires_same_mapping_policy():
    row = SimpleNamespace(
        template_code="set/generic/generic/1.0/", change_policy="append_observation"
    )
    with pytest.raises(RevisionConflict, match="explicit migration"):
        write.version_change(
            {"template": row.template_code, "policy": "update_with_history"},
            row,
            "same",
        )


@pytest.mark.parametrize("value", ["", " padded", "x" * 257])
def test_reject_inexact_operation_id(value):
    with pytest.raises(IngestionError, match="exact operation"):
        service._exact(value, "operation")


@pytest.mark.parametrize("count", [0, 2])
def test_adapter_needs_exactly_one_source_link(count):
    writer = Mock()
    query = writer.query.return_value.filter_by.return_value
    query.limit.return_value.all.return_value = [object()] * count
    with pytest.raises(RevisionConflict, match="one active source reference"):
        service._source_for(writer, SimpleNamespace(uid=1), lock=False)
