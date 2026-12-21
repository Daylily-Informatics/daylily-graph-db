"""Host-held source permissions. These objects never enter adapter templates."""

from __future__ import annotations

import io
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, ContextManager, Literal

from .contracts import IngestionError, SourceSpec

FileType = Literal["csv", "tsv", "json", "html"]


@dataclass(frozen=True, slots=True)
class SQLQuery:
    """One approved statement, its public bind names and driver-private binds."""

    statement: str = field(repr=False)
    parameters: frozenset[str] = frozenset()
    fixed: Mapping[str, Any] = field(default_factory=dict, repr=False)

    def bind(self, values: dict[str, Any]) -> dict[str, Any]:
        if self.parameters != values.keys() or self.fixed.keys() & values.keys():
            raise IngestionError("parameters do not match approved SQL query")
        return {**self.fixed, **values}


@dataclass(frozen=True, slots=True)
class PostgreSQLProfile:
    """connect() supplies a fresh, host-authorized psycopg2 connection."""

    connect: Callable[[], Any] = field(repr=False)
    queries: Mapping[str, SQLQuery] = field(repr=False)
    source_type: Literal["postgresql"] = field(init=False, default="postgresql")


@dataclass(frozen=True, slots=True)
class SQLiteProfile:
    path: Path = field(repr=False)
    queries: Mapping[str, SQLQuery] = field(repr=False)
    source_type: Literal["sqlite"] = field(init=False, default="sqlite")


@dataclass(frozen=True, slots=True)
class MongoQuery:
    """A fixed filter plus public scalar equality binds on host-selected fields."""

    collection: str
    base_filter: Mapping[str, Any] = field(repr=False)
    equality: Mapping[str, str] = field(default_factory=dict)
    object_ids: frozenset[str] = frozenset()
    projection: Mapping[str, int] | None = None

    def bind(self, values: dict[str, Any]) -> dict[str, Any]:
        if (
            values.keys() != self.equality.keys()
            or not self.object_ids <= values.keys()
        ):
            raise IngestionError("parameters do not match approved MongoDB filter")
        clauses = [dict(self.base_filter)]
        for name, path in self.equality.items():
            value = values[name]
            if name in self.object_ids:
                from bson import ObjectId

                if not isinstance(value, str) or not ObjectId.is_valid(value):
                    raise IngestionError("expected a MongoDB ObjectId parameter")
                value = ObjectId(value)
            clauses.append({path: {"$eq": value}})
        return {"$and": clauses}


@dataclass(frozen=True, slots=True)
class MongoDBProfile:
    """database is a host-managed PyMongo database with read-only grants."""

    database: Any = field(repr=False)
    queries: Mapping[str, MongoQuery] = field(repr=False)
    source_type: Literal["mongodb"] = field(init=False, default="mongodb")


@dataclass(frozen=True, slots=True)
class FileProfile:
    """A host-scoped binary stream for a single approved file or page."""

    source_type: FileType
    open_binary: Callable[[], ContextManager[BinaryIO]] = field(repr=False)

    @classmethod
    def local(cls, source_type: FileType, path: Path) -> FileProfile:
        if not path.is_absolute():
            raise IngestionError("local source path must be absolute")
        return cls(source_type, lambda: path.open("rb"))


@dataclass(frozen=True, slots=True)
class RcloneFile:
    """Optional transport. A raw one-file list avoids cat's directory semantics."""

    executable: Path = field(repr=False)
    config: Path = field(repr=False)
    remote: str = field(repr=False)
    key: str = field(repr=False)

    def open_binary(self) -> io.BytesIO:
        if not self.executable.is_absolute() or not self.config.is_absolute():
            raise IngestionError("rclone requires absolute executable and config paths")
        if (
            not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", self.remote)
            or any(part in {"", ".", ".."} for part in self.key.split("/"))
            or any(char in self.key for char in "\r\n\x00\\")
        ):
            raise IngestionError(
                "rclone requires a named remote and one relative file key"
            )
        try:
            result = subprocess.run(
                [
                    str(self.executable),
                    "cat",
                    f"{self.remote}:",
                    "--config",
                    str(self.config),
                    "--files-from-raw",
                    "-",
                    "--no-traverse",
                ],
                input=(self.key + "\n").encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            raise IngestionError(
                f"rclone file transfer failed with exit status {exc.returncode}"
            ) from None
        except OSError:
            raise IngestionError("rclone executable unavailable") from None
        return io.BytesIO(result.stdout)


Profile = PostgreSQLProfile | SQLiteProfile | MongoDBProfile | FileProfile


class SourceRegistry:
    """Bind the caller's authorized profiles before allowing any source access."""

    def __init__(self, profiles: Mapping[str, Profile]) -> None:
        self._profiles = dict(profiles)

    def resolve(self, source: SourceSpec) -> Profile:
        profile = self._profiles.get(source.connection_key)
        if profile is None:
            raise IngestionError("connection_key has no authorized source profile")
        if source.source_type != profile.source_type:
            raise IngestionError("registered source type does not match adapter")
        return profile
