"""Boundary cases for typed ingestion identities and field projections."""

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from daylily_tapdb.ingestion.contracts import IngestionError, MappingSpec, ReadSpec
from daylily_tapdb.ingestion.mapping import canonical_key, map_record, source_record


def test_composite_identity_preserves_types_and_spelling():
    uid = UUID(int=1)
    stamp = datetime(2025, 1, 1, tzinfo=UTC)
    parts = ("1", True, 1, Decimal("1.00"), 1.0, uid, stamp, stamp.date(), b"\x01")
    assert json.loads(canonical_key(parts)) == [
        ["string", "1"],
        ["boolean", "true"],
        ["integer", "1"],
        ["decimal", "1.00"],
        ["float", "1.0"],
        ["uuid", str(uid)],
        ["datetime", "2025-01-01T00:00:00+00:00"],
        ["date", "2025-01-01"],
        ["bytes", "01"],
    ]


def test_bson_identity_preserves_subtype_and_timestamp_increment():
    bson = pytest.importorskip("bson")
    oid = "0123456789abcdef01234567"
    parts = (
        bson.ObjectId(oid),
        bson.Decimal128("1.30"),
        bson.Binary(b"\xff", subtype=128),
        bson.Timestamp(42, 3),
    )
    assert json.loads(canonical_key(parts)) == [
        ["objectid", oid],
        ["decimal128", "1.30"],
        ["binary:128", "ff"],
        ["timestamp", "42:3"],
    ]
    with pytest.raises(IngestionError, match="finite"):
        canonical_key((bson.Decimal128("NaN"),))


@pytest.mark.parametrize("parts", [(), ("M-1", "  "), (b"",)])
def test_empty_key_components_are_rejected(parts):
    with pytest.raises(IngestionError, match="empty component"):
        canonical_key(parts)


def test_source_requires_an_object():
    with pytest.raises(IngestionError, match="record must be an object"):
        source_record([], ReadSpec(record_key=["id"]))


def project(value, cast, *, path="raw", relationships=(), **options):
    record = source_record(
        {"id": "M-1", "raw": value, "revision": None},
        ReadSpec(record_key=["id"], source_revision="revision"),
    )
    mapping = MappingSpec.model_validate(
        {
            "name": "sample",
            "template_code": "content/sample/basic/1.0",
            "on_change": "update_with_history",
            "fields": {"result": {"from": path, "cast": cast, **options}},
            "relationships": list(relationships),
        }
    )
    return map_record(record, mapping, ordinal=7)


@pytest.mark.parametrize(
    ("value", "cast", "expected"),
    [
        ("false", "boolean", False),
        ("+001", "integer", 1),
        ("-.25e2", "float", -25.0),
        ("12345678901234567890.00", "decimal", "12345678901234567890.00"),
        (date(2024, 2, 29), "date", "2024-02-29"),
        ("2024-02-29T06:00:00-05:00", "datetime", "2024-02-29T06:00:00-05:00"),
        ({"x": [1.25, Decimal("0.1"), None]}, "json", {"x": [1.25, 0.1, None]}),
    ],
)
def test_casts_produce_json_native_properties(value, cast, expected):
    row = project(value, cast)
    assert row.source_revision is None
    assert json.dumps(row.properties) == json.dumps({"result": expected})


@pytest.mark.parametrize(
    ("value", "cast", "reason"),
    [
        (None, "string", "null is forbidden"),
        ("False", "boolean", "cannot cast to boolean"),
        ("1.5", "integer", "cannot cast to integer"),
        ("1e999", "float", "cannot cast to float"),
        ("NaN", "decimal", "cannot cast to decimal"),
        ("2025-02-29", "date", "cannot cast to date"),
        ("2025-01-01T00:00", "datetime", "cannot cast to datetime"),
        ({1: "value"}, "json", "JSON object keys must be strings"),
        ([Decimal("1.00000000000000001")], "json", "without loss"),
        (float("inf"), "json", "without loss"),
    ],
)
def test_cast_errors_identify_field_without_disclosing_record_key(value, cast, reason):
    with pytest.raises(IngestionError) as caught:
        project(value, cast)
    message = str(caught.value)
    assert message.startswith("record 7, field sample.result: ")
    assert message.endswith(reason)
    assert "M-1" not in message


def test_nullable_field_distinguishes_absence_from_wrong_shape():
    options = dict(path="raw[0]", nullable=True, missing="null", null_values=["NA"])
    for value in ([], [None], ["NA"]):
        assert project(value, "integer", **options).properties == {"result": None}
    with pytest.raises(IngestionError, match="incompatible shape"):
        project({}, "integer", **options)
    with pytest.raises(IngestionError, match="missing path"):
        project([], "integer", path="raw[0]", nullable=True)


def test_relationship_reports_missing_target_with_ordinal():
    edge = {
        "relationship_type": "derived_from",
        "direction": "parent",
        "target_mapping": "batch",
        "target_key": ["id", "batch_id"],
    }
    with pytest.raises(IngestionError) as caught:
        project("M-2", "string", relationships=[edge])
    assert (
        str(caught.value)
        == "record 7, relationship derived_from: missing path batch_id"
    )
