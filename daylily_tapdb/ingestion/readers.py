"""Read scoped external records. Only the host registry can select connections."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from decimal import Decimal
from typing import Any, BinaryIO

from .contracts import (
    DatabaseRead,
    DelimitedRead,
    HTMLRead,
    IngestionError,
    JSONRead,
    SourceRecord,
    SourceSpec,
)
from .mapping import select, source_record
from .profiles import (
    FileProfile,
    MongoDBProfile,
    MongoQuery,
    PostgreSQLProfile,
    RcloneFile,
    SourceRegistry,
    SQLiteProfile,
    SQLQuery,
)

__all__ = [
    "FileProfile",
    "MongoDBProfile",
    "MongoQuery",
    "PostgreSQLProfile",
    "RcloneFile",
    "SQLQuery",
    "SQLiteProfile",
    "SourceRegistry",
    "read_records",
]

Row = dict[str, Any]


def _columns(names: list[str]) -> list[str]:
    if not names or any(not name.strip() for name in names):
        raise IngestionError("missing column name")
    if len(names) != len(set(names)):
        raise IngestionError("duplicate column name")
    return names


def _sql_rows(cursor: Any, query: SQLQuery, read: DatabaseRead) -> Iterator[Row]:
    binds = query.bind(read.parameters)
    if binds:
        cursor.execute(query.statement, binds)
    else:
        cursor.execute(query.statement)
    # psycopg2 server-side cursors expose the description on first fetch.
    names = None
    for row in cursor:
        if names is None:
            names = _columns([item[0] for item in cursor.description])
        yield dict(zip(names, row, strict=True))


def _database_rows(
    profile: PostgreSQLProfile | SQLiteProfile | MongoDBProfile, read: DatabaseRead
) -> Iterator[Row]:
    if read.selector not in profile.queries:
        raise IngestionError("selector has no approved query")
    if isinstance(profile, PostgreSQLProfile):
        with closing(profile.connect()) as connection:
            connection.set_session(readonly=True, autocommit=False)
            with connection.cursor(name="tapdb_source") as cursor:
                yield from _sql_rows(cursor, profile.queries[read.selector], read)
    elif isinstance(profile, SQLiteProfile):
        if not profile.path.is_absolute():
            raise IngestionError("SQLite source path must be absolute")
        uri = profile.path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            with closing(connection.cursor()) as cursor:
                yield from _sql_rows(cursor, profile.queries[read.selector], read)
    else:
        query = profile.queries[read.selector]
        predicate = query.bind(read.parameters)
        collection = profile.database[query.collection]
        with closing(collection.find(predicate, projection=query.projection)) as cursor:
            for document in cursor:
                yield dict(document)


def _delimited(stream: BinaryIO, read: DelimitedRead) -> Iterator[Row]:
    with io.TextIOWrapper(stream, encoding=read.encoding, newline="") as text:
        rows = csv.reader(
            text,
            delimiter=read.delimiter,
            quotechar=read.quotechar,
            escapechar=read.escapechar,
            doublequote=read.doublequote,
            strict=True,
        )
        names = _columns(next(rows, []))
        for row in rows:
            if len(row) != len(names):
                raise IngestionError(f"column count mismatch at line {rows.line_num}")
            yield dict(zip(names, row, strict=True))


def _unique_object(pairs: list[tuple[str, Any]]) -> Row:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise IngestionError("duplicate JSON object member")
    return obj


def _nonfinite(_value: str) -> None:
    raise IngestionError("nonfinite JSON number")


def _json_rows(stream: BinaryIO, read: JSONRead) -> Iterator[Row]:
    document = json.load(
        stream,
        parse_float=Decimal,
        object_pairs_hook=_unique_object,
        parse_constant=_nonfinite,
    )
    path = read.items.removesuffix("[*]")
    selected = document if path == "$" else select(document, path)
    if read.items.endswith("[*]"):
        if not isinstance(selected, list):
            raise IngestionError("items must select an array")
        yield from selected
    elif isinstance(selected, dict):
        yield selected
    else:
        raise IngestionError("items must select one object or use [*] for an array")


def _html_rows(stream: BinaryIO, read: HTMLRead) -> Iterator[Row]:
    try:
        from bs4 import BeautifulSoup
        from soupsieve.util import SelectorSyntaxError
    except ImportError:
        raise IngestionError("HTML requires the ingestion extra") from None

    document = BeautifulSoup(stream.read().decode(read.encoding), "html.parser")
    try:
        rows = document.select(read.rows)
        if not rows:
            raise IngestionError("HTML row selector matched no elements")
        for element in rows:
            values = {}
            for name, column in read.columns.items():
                nodes = (
                    [element]
                    if column.selector == ":scope"
                    else element.select(column.selector)
                )
                if len(nodes) != 1:
                    raise IngestionError(
                        f"HTML column {name} requires one match per row"
                    )
                if column.attribute is None:
                    values[name] = nodes[0].get_text()
                else:
                    attribute = nodes[0].get(column.attribute)
                    if not isinstance(attribute, str):
                        raise IngestionError(
                            f"HTML column {name} requires a scalar attribute"
                        )
                    values[name] = attribute
            yield values
    except SelectorSyntaxError:
        raise IngestionError("invalid HTML selector") from None


def _rows(source: SourceSpec, registry: SourceRegistry) -> Iterator[Row]:
    profile = registry.resolve(source)
    read = source.read
    if isinstance(profile, FileProfile):
        with profile.open_binary() as stream:
            if isinstance(read, DelimitedRead):
                yield from _delimited(stream, read)
            elif isinstance(read, JSONRead):
                yield from _json_rows(stream, read)
            elif isinstance(read, HTMLRead):
                yield from _html_rows(stream, read)
            else:
                raise IngestionError("file profile requires a file reader")
    elif isinstance(read, DatabaseRead):
        yield from _database_rows(profile, read)
    else:
        raise IngestionError("database profile requires a named query")


def read_records(
    source: SourceSpec, registry: SourceRegistry
) -> Iterator[SourceRecord]:
    """Exhaust before local writes. No connection or driver details escape errors."""
    seen: set[str] = set()
    try:
        with closing(_rows(source, registry)) as rows:
            for ordinal, values in enumerate(rows, 1):
                try:
                    record = source_record(values, source.read)
                except IngestionError as exc:
                    raise IngestionError(f"source row {ordinal}: {exc}") from None
                if record.record_key in seen:
                    raise IngestionError(
                        f"duplicate record key at source row {ordinal}"
                    )
                seen.add(record.record_key)
                yield record
    except IngestionError:
        raise
    except json.JSONDecodeError as exc:
        raise IngestionError(
            f"invalid JSON at line {exc.lineno}, column {exc.colno}"
        ) from None
    except (csv.Error, UnicodeError, LookupError):
        raise IngestionError(
            f"{source.source_type} value or encoding unavailable"
        ) from None
    except Exception:
        # Host-side exceptions can include credentials, SQL and the source URI.
        raise IngestionError(f"{source.source_type} source read failed") from None
