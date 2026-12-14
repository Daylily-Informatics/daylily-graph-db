"""Public benchmark conditions, collected once outside the measured intervals."""

import json
import os
import platform
import re
from pathlib import Path

# Only these public, deployment-level properties are accepted. Do not merge
# service configs, EC2 metadata documents or RDS responses into a result.
REQUIRED = {"runner_provider", "database_provider", "database_service", "placement"}
AWS_FIELDS = {"region", "zone", "instance_type"}
OPTIONAL = {
    "runner_region",
    "runner_zone",
    "runner_instance_type",
    "runner_cpu_model",
    "runner_credit_mode",
    "runner_storage",
    "database_region",
    "database_zone",
    "database_instance_type",
    "database_capacity_mode",
    "database_storage",
    "database_readers",
    "database_cluster_parameter_group_label",
    "database_instance_parameter_group_label",
    "database_encrypted",
    "database_vcpus",
    "database_ram_mib",
    "database_min_acu",
    "database_max_acu",
}


def deployment(path: Path, *, engine: str, region: str) -> dict:
    """Read deliberately supplied public labels. Never discover or infer a host."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.keys() - (REQUIRED | OPTIONAL):
        raise ValueError(
            "Supply a public environment object with only documented fields"
        )
    required = set(REQUIRED)
    for role in ("runner", "database"):
        if data.get(role + "_provider") == "aws":
            required.update(role + "_" + part for part in AWS_FIELDS)
    if required - data.keys():
        raise ValueError(
            "Missing environment fields: " + ", ".join(sorted(required - data.keys()))
        )
    for name, value in data.items():
        if name == "database_encrypted":
            if type(value) is not bool:
                raise ValueError("database_encrypted must be a boolean")
        elif name in {"database_readers", "database_vcpus", "database_ram_mib"}:
            if type(value) is not int or value < 0:
                raise ValueError(f"Expected a nonnegative integer for {name}")
        elif name in {"database_min_acu", "database_max_acu"}:
            if type(value) not in (float, int) or not 0 <= value < float("inf"):
                raise ValueError(f"Invalid capacity for {name}")
        elif not isinstance(value, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9 ()_.+-]{0,127}", value
        ):
            raise ValueError(f"Expected a public label for {name}")
    if engine == "aurora" and (
        data["database_provider"] != "aws" or data.get("database_region") != region
    ):
        raise ValueError(
            "Aurora needs the same AWS region as the explicit TapDB target"
        )
    return data


def collect(rt, path: Path, *, tuning=None) -> dict:
    """Collect supported engine and OS facts, without endpoints or principals."""
    from sqlalchemy import text

    data = deployment(path, engine=rt.engine_type, region=rt.region)
    data["runner_kernel"] = platform.release()
    data["runner_os"] = platform.system()
    data["runner_architecture"] = platform.machine()
    data["runner_logical_cpus"] = os.cpu_count()
    data["runner_ram_mib"] = (
        os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // (1024 * 1024)
    )
    if data["runner_os"] == "Linux":
        data["runner_distribution"] = platform.freedesktop_os_release()["PRETTY_NAME"]
    with (
        rt.connect(1, tuning=tuning) as conn,
        rt.actor("benchmark-environment"),
        conn.session_scope() as session,
    ):
        data.update(
            session.execute(
                text("""
            SELECT current_setting('server_version') AS postgresql_version,
                   current_setting('max_connections')::integer AS max_connections,
                   current_setting('shared_buffers') AS shared_buffers,
                   current_setting('work_mem') AS work_mem,
                   current_setting('max_parallel_workers_per_gather')::integer
                       AS max_parallel_workers_per_gather,
                   current_setting('jit') AS jit,
                   current_setting('wal_level') AS wal_level,
                   current_setting('synchronous_commit') AS synchronous_commit,
                   (SELECT version FROM pg_catalog.pg_stat_ssl
                      WHERE pid = pg_backend_pid()) AS connection_tls
        """)
            )
            .mappings()
            .one()
        )
        if rt.engine_type == "aurora":
            data["aurora_version"] = session.execute(
                text("SELECT pg_catalog.aurora_version()")
            ).scalar_one()
    return data
