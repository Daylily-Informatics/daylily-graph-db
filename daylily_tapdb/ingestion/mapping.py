"""Exact record identities and explicitly owned projections. No storage or I/O."""

from __future__ import annotations

import json
import math
import re
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from .contracts import (
    FieldSpec,
    IngestionError,
    MappedRelationship,
    MappedRow,
    MappingSpec,
    ReadSpec,
    SourceRecord,
    path_parts,
)


class _AbsentError(IngestionError):
    """A missing path is distinct from an incompatible container or explicit null."""


def select(value: Any, path: str) -> Any:
    for part in path_parts(path):
        if isinstance(part, int) and isinstance(value, list):
            if part >= len(value):
                raise _AbsentError(f"missing path {path}")
        elif isinstance(part, str) and isinstance(value, dict):
            if part not in value:
                raise _AbsentError(f"missing path {path}")
        else:
            raise IngestionError(f"incompatible shape at {path}")
        value = value[part]
    return value


def _atom(value: Any) -> tuple[str, str]:
    # Preserve type and spelling. In particular, an ObjectId, its hex text, a
    # decimal and an integer occupy different namespaces even when printed alike.
    if isinstance(value, str):
        return "string", value
    if isinstance(value, bool):
        return "boolean", "true" if value else "false"
    if isinstance(value, int):
        return "integer", str(value)
    if isinstance(value, Decimal) and value.is_finite():
        return "decimal", str(value)
    if isinstance(value, float) and math.isfinite(value):
        return "float", repr(value)
    if isinstance(value, UUID):
        return "uuid", str(value)
    if isinstance(value, datetime):
        return "datetime", value.isoformat()
    if isinstance(value, date):
        return "date", value.isoformat()
    if type(value) is bytes:
        return "bytes", value.hex()
    if type(value).__module__.startswith("bson."):
        from bson import Binary, Decimal128, ObjectId, Timestamp

        if isinstance(value, ObjectId):
            return "objectid", str(value)
        if isinstance(value, Decimal128) and value.to_decimal().is_finite():
            return "decimal128", str(value)
        if isinstance(value, Binary):
            return f"binary:{value.subtype}", value.hex()
        if isinstance(value, Timestamp):
            return "timestamp", f"{value.time}:{value.inc}"
    raise IngestionError("expected a finite, non-null scalar")


def canonical_key(parts: tuple[Any, ...]) -> str:
    typed = [_atom(part) for part in parts]
    if not typed or any(not value.strip() for _, value in typed):
        raise IngestionError("record key has an empty component")
    return json.dumps(typed, ensure_ascii=False, separators=(",", ":"))


def _metadata(values: dict[str, Any], path: str | None) -> str | None:
    if path is None:
        return None
    value = select(values, path)
    if value is None:
        return None
    return _atom(value)[1]


def source_record(values: dict[str, Any], read: ReadSpec) -> SourceRecord:
    if not isinstance(values, dict):
        raise IngestionError("record must be an object")
    parts = tuple(select(values, path) for path in read.record_key)
    return SourceRecord(
        record_key=canonical_key(parts),
        values=values,
        native_key=parts,
        source_revision=_metadata(values, read.source_revision),
        continuation=_metadata(values, read.continuation),
        observed_at=datetime.now(UTC),
    )


def _json_value(value: Any) -> Any:
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise IngestionError("JSON object keys must be strings")
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, Decimal) and value.is_finite():
        number = float(value)
        if math.isfinite(number) and Decimal(str(number)) == value:
            return number
    raise IngestionError("value cannot be represented as JSON without loss")


def _cast(value: Any, spec: FieldSpec) -> Any:
    if value is None or (isinstance(value, str) and value in spec.null_values):
        if not spec.nullable:
            raise IngestionError("null is forbidden")
        return None
    if spec.cast == "json":
        return _json_value(value)
    kind, text = _atom(value)
    if spec.cast == "string":
        return text
    if spec.cast == "boolean":
        if text in ("true", "false") and kind in ("boolean", "string"):
            return text == "true"
    if spec.cast == "integer" and kind in ("string", "integer"):
        if re.fullmatch(r"[+-]?[0-9]+", text):
            return int(text)
    if spec.cast in ("float", "decimal") and kind in (
        "string",
        "integer",
        "decimal",
        "decimal128",
        "float",
    ):
        if re.fullmatch(
            r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?", text
        ):
            if spec.cast == "decimal":
                # JSON-native string retains arbitrary precision and trailing zeros.
                return str(Decimal(text))
            number = float(text)
            if math.isfinite(number):
                return number
    if spec.cast == "date" and kind in ("string", "date"):
        return date.fromisoformat(text).isoformat()
    if spec.cast == "datetime" and kind in ("string", "datetime"):
        parsed = datetime.fromisoformat(text)
        if parsed.utcoffset() is not None:
            return parsed.isoformat()
    raise IngestionError(f"cannot cast to {spec.cast}")


def _property(values: dict[str, Any], spec: FieldSpec) -> Any:
    try:
        value = select(values, spec.path)
    except _AbsentError:
        if spec.missing == "null":
            return None
        raise
    try:
        return _cast(value, spec)
    except IngestionError:
        raise
    except (ValueError, OverflowError, InvalidOperation):
        raise IngestionError(f"cannot cast to {spec.cast}") from None


def map_record(
    record: SourceRecord, mapping: MappingSpec, *, ordinal: int | None = None
) -> MappedRow:
    """Map a single row. The caller resolves relationships inside this import."""
    # The service can report an ordinal before a row is approved for display.
    label = record.record_key if ordinal is None else str(ordinal)
    properties = {}
    units = {}
    relationships = []
    for name, spec in mapping.fields.items():
        try:
            properties[name] = _property(record.values, spec)
        except IngestionError as exc:
            raise IngestionError(
                f"record {label}, field {mapping.name}.{name}: {exc}"
            ) from None
        if spec.unit is not None:
            units[name] = spec.unit
    for edge in mapping.relationships:
        try:
            parts = tuple(select(record.values, path) for path in edge.target_key)
            target_key = canonical_key(parts)
        except IngestionError as exc:
            raise IngestionError(
                f"record {label}, relationship {edge.relationship_type}: {exc}"
            ) from None
        relationships.append(
            MappedRelationship(
                relationship_type=edge.relationship_type,
                direction=edge.direction,
                target_mapping=edge.target_mapping,
                target_key=target_key,
            )
        )
    return MappedRow(
        mapping_name=mapping.name,
        template_code=mapping.template_code,
        change_policy=mapping.change_policy,
        record_key=record.record_key,
        properties=properties,
        units=units,
        relationships=tuple(relationships),
        observed_at=record.observed_at,
        source_revision=record.source_revision,
        continuation=record.continuation,
    )
