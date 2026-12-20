"""Explicit, offline Aurora provisioning inputs shared by the CLI and stack tests."""

from daylily_tapdb.aurora.config import AuroraConfig


def provisioning_fields() -> dict:
    return {
        "region": "us-east-1",
        "stack_name": "Dayhoff-test-cluster",
        "cluster_identifier": "dayhoff-test-cluster",
        "instance_class": "db.r6g.large",
        "vpc_id": "vpc-abc123",
        "subnet_ids": ("subnet-aaa", "subnet-bbb"),
        "runner_security_group_id": "sg-abc123",
        "database": "tapdb_dev",
        "operator_user": "tapdb_operator",
        "runtime_user": "tapdb_runtime",
        "iam_auth": False,
        "tags": {"tapdb-cost-center": "testing", "tapdb-project": "tapdb-dev"},
    }


def provisioning_config(**overrides) -> AuroraConfig:
    return AuroraConfig.from_dict({**provisioning_fields(), **overrides})
