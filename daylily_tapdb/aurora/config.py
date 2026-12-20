"""Explicit inputs for provisioning a private Aurora PostgreSQL writer."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from daylily_tapdb.postgres_versions import POSTGRES_VERSION

# Custom names use letters, digits and single hyphens. RDS also exposes
# provider-managed names such as default.aurora-postgresql18.
PARAMETER_GROUP_NAME_PATTERN = r"(?:default\.)?[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*"


@dataclass(frozen=True, kw_only=True)
class AuroraConfig:
    """The supplied subnets and runner security group belong to the caller."""

    region: str
    stack_name: str
    cluster_identifier: str
    instance_class: str
    vpc_id: str
    subnet_ids: tuple[str, ...]
    runner_security_group_id: str
    database: str
    operator_user: str
    runtime_user: str
    iam_auth: bool
    tags: dict[str, str]
    engine_version: str = POSTGRES_VERSION
    deletion_protection: bool = True
    cloudformation_role_arn: str | None = None
    cluster_parameter_group_name: str | None = None
    writer_parameter_group_name: str | None = None

    def __post_init__(self) -> None:
        for key in ("cluster_parameter_group_name", "writer_parameter_group_name"):
            name = getattr(self, key)
            if name is not None and (
                not isinstance(name, str)
                or len(name) > 255
                or not re.fullmatch(PARAMETER_GROUP_NAME_PATTERN, name)
            ):
                raise ValueError(
                    f"Invalid existing Aurora parameter group name for {key}"
                )
        for name in ("region", "cluster_identifier", "instance_class", "database"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value or value != value.strip():
                raise ValueError(f"AuroraConfig requires an explicit {name}")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,127}", self.stack_name):
            raise ValueError("Specify an explicit CloudFormation stack name")
        if self.cloudformation_role_arn is not None and not re.fullmatch(
            r"arn:aws(?:-us-gov|-cn)?:iam::[0-9]{12}:role/"
            r"(?:[A-Za-z0-9_+=,.@-]+/)*[A-Za-z0-9_+=,.@-]{1,64}",
            self.cloudformation_role_arn,
        ):
            raise ValueError("Invalid CloudFormation execution role ARN")
        if self.engine_version != POSTGRES_VERSION:
            raise ValueError(
                f"Aurora PostgreSQL EngineVersion must be {POSTGRES_VERSION}"
            )
        if not re.fullmatch(r"vpc-[0-9a-f]+", self.vpc_id):
            raise ValueError("An explicit VPC ID is required")
        if not re.fullmatch(r"sg-[0-9a-f]+", self.runner_security_group_id):
            raise ValueError("An explicit runner security group ID is required")
        if (
            not isinstance(self.subnet_ids, (tuple, list))
            or len(self.subnet_ids) < 2
            or any(not re.fullmatch(r"subnet-[0-9a-f]+", s) for s in self.subnet_ids)
            or len(self.subnet_ids) != len(set(self.subnet_ids))
        ):
            raise ValueError("Specify at least two distinct private subnet IDs")
        object.__setattr__(self, "subnet_ids", tuple(self.subnet_ids))
        for name in (self.operator_user, self.runtime_user):
            if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,62}", name):
                raise ValueError("Explicit database role names are required")
        if self.operator_user == self.runtime_user:
            raise ValueError("Operator and runtime users must differ")
        if not isinstance(self.iam_auth, bool):
            raise ValueError("Specify runtime iam_auth as true or false")
        required = ("tapdb-cost-center", "tapdb-project")
        missing = [key for key in required if not str(self.tags.get(key) or "").strip()]
        if missing:
            raise ValueError(
                "AuroraConfig tags missing required keys: " + ", ".join(missing)
            )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AuroraConfig:
        """Reject obsolete public or CIDR inputs instead of silently ignoring them."""
        return cls(**data)
