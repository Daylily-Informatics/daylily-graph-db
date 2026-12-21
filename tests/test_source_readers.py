"""Reader fixtures only. No live endpoints, credentials or TapDB objects."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from daylily_tapdb.ingestion.contracts import (
    SOURCE_TYPES,
    IngestionError,
    SourceSpec,
    source_schema,
)
from daylily_tapdb.ingestion.mapping import map_record
from daylily_tapdb.ingestion.readers import (
    FileProfile,
    MongoDBProfile,
    MongoQuery,
    PostgreSQLProfile,
    RcloneFile,
    SourceRegistry,
    SQLiteProfile,
    SQLQuery,
    read_records,
)


def adapter(source_type="json", **read):
    return {
        "properties": {
            "source_type": source_type,
            "connection_key": "catalog",
            "read": {"record_key": ["sku"], **read},
            "mappings": [
                {
                    "name": "product",
                    "template_code": "catalog/product/item/1.0",
                    "on_change": "update_with_history",
                    "fields": {"sku": {"from": "sku", "cast": "string"}},
                }
            ],
        }
    }


def records(config, data):
    source = SourceSpec.from_json_addl(config)
    profile = FileProfile(source.source_type, lambda: io.BytesIO(data))
    return list(read_records(source, SourceRegistry({"catalog": profile})))


@pytest.mark.parametrize("source_type", SOURCE_TYPES)
def test_schema_binds_one_source_type(source_type):
    schema = source_schema(source_type)
    assert schema["properties"]["source_type"]["const"] == source_type
    assert schema["additionalProperties"] is False


def test_json_nested_mapping_and_exact_multiple_keys():
    config = adapter(
        items="$.products[*]",
        source_revision="revision",
        continuation="cursor",
        record_key=["supplier", '["part.id"]'],
    )
    mappings = config["properties"]["mappings"]
    mappings[0]["fields"] = {
        "sku": {"from": '["part.id"]', "cast": "string"},
        "tags": {"from": "details.tags", "cast": "json"},
        "description": {
            "from": "description",
            "cast": "string",
            "nullable": True,
            "missing": "null",
        },
    }
    mappings.append(
        {
            "name": "price",
            "template_code": "catalog/product/price/1.0",
            "on_change": "append_observation",
            "fields": {
                "amount": {"from": "prices[0]", "cast": "decimal", "unit": "USD"}
            },
            "relationships": [
                {
                    "relationship_type": "has_price",
                    "direction": "parent",
                    "target_mapping": "product",
                    "target_key": ["supplier", '["part.id"]'],
                }
            ],
        }
    )
    rows = records(
        config,
        b'{"products":[{"supplier":"west","part.id":"001",'
        b'"revision":"rA","cursor":12,"prices":[12.00],"details":{"tags":["a"]}}]}',
    )
    product, price = [
        map_record(rows[0], m) for m in SourceSpec.from_json_addl(config).mappings
    ]
    assert product.properties == {"sku": "001", "tags": ["a"], "description": None}
    assert rows[0].native_key == ("west", "001")
    assert price.properties == {"amount": "12.00"}
    assert price.relationships[0].target_key == product.record_key
    assert price.units == {"amount": "USD"}
    assert price.source_revision == "rA" and price.continuation == "12"
    assert price.observed_at.utcoffset() is not None


def test_key_ignores_order_and_selector_but_preserves_type():
    first = records(adapter(items="$[*]"), b'[{"sku":"1"},{"sku":1}]')
    second = records(adapter(items="$.rows[*]"), b'{"rows":[{"sku":1},{"sku":"1"}]}')
    assert first[0].record_key != first[1].record_key
    assert first[0].record_key == second[1].record_key


@pytest.mark.parametrize(
    "payload, reason",
    [
        (b'[{"sku":1},{"sku":1}]', "duplicate record key"),
        (b'[{"sku":1,"sku":2}]', "duplicate JSON"),
        (b"[{}]", "missing path"),
        (b'[{"sku":null}]', "non-null scalar"),
        (b'{"sku":"abc"}', "array"),
    ],
)
def test_malformed_rows_are_visible(payload, reason):
    with pytest.raises(IngestionError, match=reason):
        records(adapter(items="$[*]"), payload)


def test_rejects_undeclared_behavior_and_executable_settings():
    config = adapter(items="$")
    del config["properties"]["mappings"][0]["on_change"]
    with pytest.raises(IngestionError, match="on_change"):
        SourceSpec.from_json_addl(config)
    for read in (
        {"selector": "all", "sql": "SELECT 1"},
        {"selector": "all", "parameters": {"password": "forbidden"}},
        {"selector": "all", "parameters": {"filter": {"op": "all"}}},
    ):
        with pytest.raises(IngestionError):
            SourceSpec.from_json_addl(adapter("postgresql", **read))


def test_invalid_cast_names_field_and_key_without_source_value():
    config = adapter(items="$")
    config["properties"]["mappings"][0]["fields"]["cost"] = {
        "from": "amount",
        "cast": "integer",
    }
    (row,) = records(config, b'{"sku":"first","amount":"sensitive"}')
    with pytest.raises(IngestionError, match="first.*product.cost") as failure:
        map_record(row, SourceSpec.from_json_addl(config).mappings[0])
    assert "sensitive" not in str(failure.value)


@pytest.mark.parametrize(("kind", "sep"), [("csv", ","), ("tsv", "\t")])
def test_delimited_rows_preserve_quoted_separator_and_fail_on_ragged_rows(kind, sep):
    config = adapter(
        kind,
        delimiter=sep,
        encoding="utf-8",
        quotechar='"',
        doublequote=True,
        escapechar=None,
    )
    (row,) = records(config, f'sku{sep}label\n001{sep}"A{sep}B"\n'.encode())
    assert row.values == {"sku": "001", "label": f"A{sep}B"}
    with pytest.raises(IngestionError, match="column count mismatch"):
        records(config, f"sku{sep}label\n001\n".encode())
    with pytest.raises(IngestionError, match="duplicate column"):
        records(config, f"sku{sep}sku\n".encode())


def test_html_requires_exactly_one_cell():
    pytest.importorskip("bs4")
    config = adapter(
        "html",
        encoding="utf-8",
        rows="table tr",
        columns={
            "sku": {"selector": ":scope", "attribute": "data-sku"},
            "amount": {"selector": "td"},
        },
    )
    (row,) = records(config, b'<table><tr data-sku="abc"><td>3</td></tr></table>')
    assert row.values == {"sku": "abc", "amount": "3"}
    with pytest.raises(IngestionError, match="one match"):
        records(config, b'<table><tr data-sku="abc"><td>3</td><td>2</td></tr></table>')


def test_postgresql_host_statement_and_named_inputs():
    source = SourceSpec.from_json_addl(
        adapter("postgresql", selector="items", parameters={"n": 4})
    )
    connect = MagicMock()
    cursor = connect.return_value.cursor.return_value.__enter__.return_value
    cursor.description = [("sku",)]
    cursor.__iter__.return_value = iter([("part",)])
    query = SQLQuery("SELECT sku FROM products WHERE n=%(n)s", frozenset({"n"}))
    registry = SourceRegistry({"catalog": PostgreSQLProfile(connect, {"items": query})})
    (row,) = read_records(source, registry)
    assert row.native_key == ("part",)
    connect.return_value.set_session.assert_called_once_with(
        readonly=True, autocommit=False
    )
    cursor.execute.assert_called_once_with(query.statement, {"n": 4})


def test_sqlite_read_only_uri_and_unknown_selector():
    source = SourceSpec.from_json_addl(adapter("sqlite", selector="items"))
    query = SQLQuery("SELECT sku FROM products")
    with patch("sqlite3.connect") as connect:
        profile = SQLiteProfile(Path("/data/items.sqlite"), {"items": query})
        list(read_records(source, SourceRegistry({"catalog": profile})))
        connect.assert_called_once_with("file:///data/items.sqlite?mode=ro", uri=True)
        profile = SQLiteProfile(Path("/data/items.sqlite"), {})
        with pytest.raises(IngestionError, match="no approved query"):
            list(read_records(source, SourceRegistry({"catalog": profile})))


def test_mongo_scope_cannot_be_replaced_by_public_equality():
    source = SourceSpec.from_json_addl(
        adapter("mongodb", selector="items", parameters={"kind": "box"})
    )
    collection = MagicMock()
    collection.find.return_value.__iter__.return_value = iter([{"sku": "abc"}])
    query = MongoQuery("items", {"region": "west"}, {"kind": "category"})
    profile = MongoDBProfile({"items": collection}, {"items": query})
    (row,) = read_records(source, SourceRegistry({"catalog": profile}))
    assert row.native_key == ("abc",)
    collection.find.assert_called_once_with(
        {"$and": [{"region": "west"}, {"category": {"$eq": "box"}}]}, projection=None
    )


def test_transport_is_one_literal_file_and_propagates_transfer_failure():
    transport = RcloneFile(
        Path("/bin/rclone"), Path("/etc/rclone.conf"), "supplier", "a file.csv"
    )
    with patch(
        "subprocess.run", side_effect=subprocess.CalledProcessError(3, ["rclone"])
    ) as run:
        with pytest.raises(IngestionError, match="exit status 3"):
            transport.open_binary()
        assert run.call_args.kwargs["input"] == b"a file.csv\n"
        assert "--files-from-raw" in run.call_args.args[0]
    denied = RcloneFile(
        Path("/bin/rclone"), Path("/etc/rclone.conf"), "supplier", "a\nb"
    )
    with pytest.raises(IngestionError, match="one relative file"):
        denied.open_binary()
