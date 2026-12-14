"""Aurora-specific configuration dataclass.

Holds all parameters needed to provision and connect to an AWS RDS Aurora
PostgreSQL cluster.  The ``tags`` field always includes the mandatory
``lsmc-cost-center`` and ``lsmc-project`` keys (with sensible defaults).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from daylily_tapdb.aurora.cfn_template import DEFAULT_ENGINE_VERSION


def _default_tags() -> dict[str, str]:
    return {
        "lsmc-cost-center": "global",
        "lsmc-project": "tapdb-us-west-2",
    }


@dataclass
class AuroraConfig:
    """Configuration for an Aurora PostgreSQL cluster.

    Attributes:
        region: AWS region (e.g. ``us-west-2``).
        cluster_identifier: RDS cluster identifier.
        instance_class: Instance class (e.g. ``db.r6g.large``).
        engine_version: Aurora PostgreSQL engine version.
        vpc_id: VPC to deploy into.
        subnet_ids: Subnets for the DB subnet group.
        security_group_ids: Security groups attached to the cluster.
        iam_auth: Whether IAM database authentication is enabled.
        ssl: Whether to require SSL connections.
        tags: AWS resource tags.  ``lsmc-cost-center`` and ``lsmc-project``
            are always present (defaults: ``global`` / ``tapdb-{region}``).
    """

    region: str = "us-west-2"
    cluster_identifier: str = ""
    instance_class: str = "db.r6g.large"
    engine_version: str = DEFAULT_ENGINE_VERSION
    vpc_id: str = ""
    cidr: str = "10.0.0.0/8"
    subnet_ids: list[str] = field(default_factory=list)
    security_group_ids: list[str] = field(default_factory=list)
    iam_auth: bool = True
    ssl: bool = True
    publicly_accessible: bool = False
    deletion_protection: bool = True
    tags: dict[str, str] = field(default_factory=_default_tags)

    def __post_init__(self) -> None:
        required = ("lsmc-cost-center", "lsmc-project")
        missing = [key for key in required if not str(self.tags.get(key) or "").strip()]
        if missing:
            raise ValueError(
                "AuroraConfig tags missing required keys: " + ", ".join(missing)
            )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AuroraConfig:
        """Build an ``AuroraConfig`` from a plain dict (e.g. parsed YAML)."""
        known_fields = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        filtered = {k: v for k, v in data.items() if k in known_fields}
        return cls(**filtered)
