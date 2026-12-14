"""Explicit, typed PostgreSQL workload settings for TapDB runtime connections."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class PostgreSQLTuning:
    """Per-connection defaults or per-transaction overrides, never role settings."""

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

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any]) -> PostgreSQLTuning:
        if not isinstance(values, Mapping):
            raise ValueError("postgresql_tuning must be a mapping")
        for key, value in values.items():
            if key not in cls.__dataclass_fields__ or type(value) is not int:
                raise ValueError(f"Invalid postgresql_tuning field or value: {key}")
        return cls(**values)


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


def target_options(cfg: Mapping[str, Any]) -> dict[str, Any]:
    """Convert only explicitly present runtime configuration to constructor arguments."""
    args: dict[str, Any] = {}
    if "postgresql_tuning" in cfg:
        args["tuning"] = PostgreSQLTuning.from_mapping(cfg["postgresql_tuning"])
    if "query_cache_size" in cfg:
        args["query_cache_size"] = cfg["query_cache_size"]
    return args


def runtime_options(cfg: Mapping[str, Any]) -> dict[str, Any]:
    """Read the named target's optional native execution and session settings."""
    args = target_options(cfg)
    if "debug_timing" in cfg:
        if type(cfg["debug_timing"]) is not bool:
            raise ValueError("debug_timing must be a boolean")
        args["debug_timing"] = cfg["debug_timing"]
    if "execution" in cfg:
        from daylily_tapdb.execution import ExecutionConfig

        args["execution"] = ExecutionConfig.from_mapping(cfg["execution"])
    return args
