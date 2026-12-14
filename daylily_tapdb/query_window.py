"""Explicit time ranges for caller-owned SQLAlchemy queries."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, true
from sqlalchemy.sql import ColumnElement
from sqlalchemy.sql.elements import TextClause


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Query window requires a timezone-aware datetime")
    return value.astimezone(UTC)


def _duration(value: str | timedelta) -> timedelta:
    if isinstance(value, timedelta):
        if value <= timedelta(0):
            raise ValueError("window must be positive")
        return value
    if not isinstance(value, str) or not (
        match := re.fullmatch(r"([1-9][0-9]*)([smhdw])", value)
    ):
        raise ValueError("window must be a positive duration, e.g. 24h or 7d")
    return timedelta(
        seconds=int(match[1])
        * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[match[2]]
    )


@dataclass(frozen=True, slots=True)
class QueryWindow:
    """Resolved [since, until) UTC bounds. Reuse this value for every page."""

    since: datetime | None = None
    until: datetime | None = None

    def __post_init__(self) -> None:
        for field in ("since", "until"):
            value = getattr(self, field)
            if value is not None:
                object.__setattr__(self, field, _utc(value))
        if (
            self.since is not None
            and self.until is not None
            and self.since >= self.until
        ):
            raise ValueError("since must precede until")

    @classmethod
    def resolve(
        cls,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        window: str | timedelta | None = None,
        deep: bool = False,
        default_window: str | timedelta | None = None,
    ) -> QueryWindow:
        """An operation may opt in to a default. Explicit bounds always supersede it."""
        if type(deep) is not bool:
            raise ValueError("deep must be a boolean")
        if deep:
            if any(v is not None for v in (since, until, window)):
                raise ValueError("deep cannot be combined with time filters")
            return cls()
        if since is None and until is None and window is None:
            window = default_window
        if window is not None:
            if since is not None:
                raise ValueError("since and window are mutually exclusive")
            until = datetime.now(UTC) if until is None else _utc(until)
            try:
                since = until - _duration(window)
            except OverflowError as exc:
                raise ValueError("window exceeds the datetime range") from exc
        return cls(since, until)

    def predicate(self, column: Any) -> ColumnElement[bool]:
        """Compose trusted ORM columns and aliases without wrapping the column."""
        element = (
            column.__clause_element__()
            if hasattr(column, "__clause_element__")
            else column
        )
        if not isinstance(element, ColumnElement) or isinstance(element, TextClause):
            raise TypeError("a SQLAlchemy timestamp column is required")
        clauses = []
        if self.since is not None:
            clauses.append(element >= self.since)
        if self.until is not None:
            clauses.append(element < self.until)
        return and_(true(), *clauses)
