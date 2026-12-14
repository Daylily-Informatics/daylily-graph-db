"""Explicit, typed PostgreSQL workload settings for TapDB runtime connections."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class PostgreSQLTuning:
    """Explicit startup settings for each new runtime connection."""

    work_mem_kb: int | None = None
    max_parallel_workers_per_gather: int | None = None

    def __post_init__(self) -> None:
        # PostgreSQL's work_mem is in KiB, with a minimum of 64 KiB.
        for field, minimum in (
            ("work_mem_kb", 64),
            ("max_parallel_workers_per_gather", 0),
        ):
            value = getattr(self, field)
            if value is not None and (type(value) is not int or value < minimum):
                raise ValueError(f"{field} must be an integer >= {minimum}")

    def settings(self) -> tuple[tuple[str, str], ...]:
        settings = []
        if self.work_mem_kb is not None:
            settings.append(("work_mem", f"{self.work_mem_kb}kB"))
        if self.max_parallel_workers_per_gather is not None:
            settings.append(
                (
                    "max_parallel_workers_per_gather",
                    str(self.max_parallel_workers_per_gather),
                )
            )
        return tuple(settings)


def engine_options(
    tuning: PostgreSQLTuning | None = None, query_cache_size: int | None = None
) -> dict[str, Any]:
    """Set libpq startup options on every new physical connection, including replacements."""
    options: dict[str, Any] = {}
    if tuning is not None:
        if type(tuning) is not PostgreSQLTuning:
            raise ValueError("tuning must be a PostgreSQLTuning")
        pg_options = " ".join(f"-c{key}={value}" for key, value in tuning.settings())
        if pg_options:
            options["connect_args"] = {"options": pg_options}
    if query_cache_size is not None:
        if type(query_cache_size) is not int or query_cache_size < 0:
            raise ValueError("query_cache_size must be a non-negative integer")
        options["query_cache_size"] = query_cache_size
    return options
