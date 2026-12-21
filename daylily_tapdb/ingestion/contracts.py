"""Non-executable, source-specific contracts for one configured adapter."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from typing import Annotated, Any, Literal, Self, get_args

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    create_model,
    field_validator,
    model_validator,
)


class IngestionError(ValueError):
    """Public ingestion error. Never include source credentials or raw row values."""


SourceType = Literal["postgresql", "sqlite", "mongodb", "csv", "tsv", "json", "html"]
SOURCE_TYPES = get_args(SourceType)
ChangePolicy = Literal["update_with_history", "append_observation"]
Direction = Literal["parent", "child"]
Name = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_-]*$")]
Text = Annotated[str, Field(min_length=1, pattern=r"^[^\x00-\x1f\x7f]+$")]
Parameter = str | int | float | bool | None


# Paths are selectors only. Bracket notation quotes literal keys containing dots.
_COMPONENT = re.compile(
    r"(?:^|\.)([^.$\[\]\x00-\x1f]+)|\[(0|[1-9][0-9]*)\]"
    r'|\[("(?:[^"\\]|\\.)*")\]'
)


def path_parts(path: str) -> tuple[str | int, ...]:
    start = 1 if path.startswith("$") else 0
    parts = []
    while start < len(path):
        match = _COMPONENT.match(path, start)
        if not match:
            raise IngestionError("invalid field path")
        key, index, quoted = match.groups()
        if quoted is not None:
            try:
                parts.append(json.loads(quoted))
            except ValueError:
                raise IngestionError("invalid quoted field name") from None
        elif index is not None:
            parts.append(int(index))
        else:
            parts.append(key)
        start = match.end()
    if not parts:
        raise IngestionError("expected a field path")
    return tuple(parts)


def _valid_path(value: str) -> str:
    path_parts(value)
    return value


Path = Annotated[Text, AfterValidator(_valid_path)]
KeyPaths = Annotated[list[Path], Field(min_length=1)]


class _Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        frozen=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
        serialize_by_alias=True,
    )

    @classmethod
    def from_json_addl(cls, json_addl: dict[str, Any]) -> Self:
        if not isinstance(json_addl, dict) or not isinstance(
            json_addl.get("properties"), dict
        ):
            raise IngestionError("json_addl.properties must be an object")
        try:
            return cls.model_validate(json_addl["properties"])
        except ValidationError as exc:
            error = exc.errors(include_input=False, include_url=False)[0]
            location = ".".join(str(item) for item in error["loc"])
            path = f"properties.{location}" if location else "properties"
            raise IngestionError(f"{path}: {error['msg']}") from None


class ReadSpec(_Contract):
    record_key: KeyPaths
    source_revision: Path | None = None
    continuation: Path | None = None

    @field_validator("record_key")
    @classmethod
    def unique_key_parts(cls, value: list[str]) -> list[str]:
        if len({path_parts(path) for path in value}) != len(value):
            raise ValueError("duplicate record key component")
        return value


class DatabaseRead(ReadSpec):
    selector: Name
    parameters: dict[Name, Parameter] = Field(default_factory=dict)

    @field_validator("parameters")
    @classmethod
    def public_parameters(cls, values: dict[str, Parameter]) -> dict[str, Parameter]:
        for key, value in values.items():
            if re.search(
                r"password|passwd|secret|token|credential|private[-_]?key|"
                r"api[-_]?key|^(sql|query|dsn|url|uri|connection)$",
                key,
                re.IGNORECASE,
            ) or (isinstance(value, str) and "://" in value):
                raise ValueError("parameters must be public scalar bind values")
        return values


class DelimitedRead(ReadSpec):
    encoding: Text
    quotechar: Annotated[str, Field(min_length=1, max_length=1)]
    doublequote: bool
    escapechar: Annotated[str, Field(min_length=1, max_length=1)] | None


class CSVRead(DelimitedRead):
    delimiter: Literal[","]


class TSVRead(DelimitedRead):
    delimiter: Literal["\t"]


class JSONRead(ReadSpec):
    items: Text

    @field_validator("items")
    @classmethod
    def object_or_array(cls, value: str) -> str:
        if not value.startswith("$"):
            raise ValueError("items must start at the JSON document root")
        root = value.removesuffix("[*]")
        if root != "$":
            path_parts(root)
        return value


class HTMLColumn(_Contract):
    selector: Text
    attribute: Name | None = None


class HTMLRead(ReadSpec):
    encoding: Text
    rows: Text
    columns: Annotated[dict[Name, HTMLColumn], Field(min_length=1)]


_READ_TYPES: dict[str, type[ReadSpec]] = {
    "postgresql": DatabaseRead,
    "sqlite": DatabaseRead,
    "mongodb": DatabaseRead,
    "csv": CSVRead,
    "tsv": TSVRead,
    "json": JSONRead,
    "html": HTMLRead,
}


class FieldSpec(_Contract):
    path: Path = Field(alias="from")
    cast: Literal[
        "string", "integer", "decimal", "float", "boolean", "date", "datetime", "json"
    ]
    unit: Text | None = None
    nullable: bool = False
    missing: Literal["error", "null"] = "error"
    null_values: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def null_policy(self) -> Self:
        if not self.nullable and (self.missing == "null" or self.null_values):
            raise ValueError("null substitution requires nullable=true")
        return self


class RelationshipSpec(_Contract):
    relationship_type: Name
    direction: Direction
    target_mapping: Name
    target_key: KeyPaths


class MappingSpec(_Contract):
    name: Name
    template_code: Annotated[
        str,
        Field(
            pattern=r"^[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+/[0-9]+(\.[0-9]+)*/?$"
        ),
    ]
    change_policy: ChangePolicy = Field(alias="on_change")
    fields: Annotated[dict[Name, FieldSpec], Field(min_length=1)]
    relationships: list[RelationshipSpec] = Field(default_factory=list)

    @field_validator("fields")
    @classmethod
    def owned_properties(cls, value: dict[str, FieldSpec]) -> dict[str, FieldSpec]:
        if any(
            name == "object_euid" or name.endswith("_object_euid") for name in value
        ):
            raise ValueError("declare object relationships through relationships")
        return value


class SourceSpec(_Contract):
    source_type: SourceType
    connection_key: Name
    read: DatabaseRead | CSVRead | TSVRead | JSONRead | HTMLRead
    mappings: Annotated[tuple[MappingSpec, ...], Field(min_length=1)]

    @model_validator(mode="before")
    @classmethod
    def read_shape(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        data = dict(data)
        source_type = data.get("source_type")
        if (
            isinstance(source_type, str)
            and source_type in _READ_TYPES
            and "read" in data
        ):
            data["read"] = _READ_TYPES[source_type].model_validate(data["read"])
        if isinstance(data.get("mappings"), list):
            data["mappings"] = tuple(data["mappings"])
        return data

    @model_validator(mode="after")
    def validate_targets(self) -> Self:
        names = {mapping.name for mapping in self.mappings}
        if len(names) != len(self.mappings):
            raise ValueError("mapping names must be unique")
        for mapping in self.mappings:
            for relationship in mapping.relationships:
                if relationship.target_mapping not in names:
                    raise ValueError("relationship refers to undeclared target mapping")
                if len(relationship.target_key) != len(self.record_key):
                    raise ValueError("relationship key must match record key arity")
        return self

    @property
    def record_key(self) -> list[str]:
        return self.read.record_key

    @property
    def selector(self) -> str:
        if isinstance(self.read, DatabaseRead):
            return self.read.selector
        if isinstance(self.read, JSONRead):
            return self.read.items
        if isinstance(self.read, HTMLRead):
            return self.read.rows
        return self.connection_key


@lru_cache(maxsize=len(SOURCE_TYPES))
def _source_model(source_type: str) -> type[SourceSpec]:
    if source_type not in _READ_TYPES:
        raise IngestionError("unsupported source type")
    return create_model(
        f"{source_type.title()}SourceSpec",
        __base__=SourceSpec,
        source_type=(Literal[source_type], ...),
        read=(_READ_TYPES[source_type], ...),
    )


def source_schema(source_type: str) -> dict[str, Any]:
    """Return the exact JSON Schema for the properties of one adapter type."""
    return _source_model(source_type).model_json_schema(by_alias=True)


@dataclass(frozen=True, slots=True)
class SourceRecord:
    record_key: str
    values: dict[str, Any] = field(repr=False)
    observed_at: datetime
    source_revision: str | None = None
    continuation: str | None = None
    native_key: tuple[Any, ...] = field(default=(), repr=False)


@dataclass(frozen=True, slots=True)
class MappedRelationship:
    relationship_type: str
    direction: Direction
    target_mapping: str
    target_key: str


@dataclass(frozen=True, slots=True)
class MappedRow:
    mapping_name: str
    template_code: str
    change_policy: ChangePolicy
    record_key: str
    properties: dict[str, Any] = field(repr=False)
    units: dict[str, str]
    relationships: tuple[MappedRelationship, ...]
    observed_at: datetime
    source_revision: str | None
    continuation: str | None
