"""Tests for tapdb aurora CLI commands."""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from typer.testing import CliRunner

from daylily_tapdb.cli import build_app

runner = CliRunner()

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip(s: str) -> str:
    return _ANSI_RE.sub("", s)


def _write_config(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    domain_registry = path.parent / "domain_code_registry.json"
    prefix_registry = path.parent / "prefix_ownership_registry.json"
    domain_registry.write_text(
        '{"version":"0.4.0","domains":{"Z":{"name":"test-localhost"}}}\n',
        encoding="utf-8",
    )
    prefix_registry.write_text(
        (
            '{"version":"0.4.0","ownership":{"Z":{'
            '"TPX":{"issuer_app_code":"daylily-tapdb"},'
            '"EDG":{"issuer_app_code":"daylily-tapdb"},'
            '"ADT":{"issuer_app_code":"daylily-tapdb"},'
            '"SYS":{"issuer_app_code":"daylily-tapdb"},'
            '"MSG":{"issuer_app_code":"daylily-tapdb"}}}}\n'
        ),
        encoding="utf-8",
    )
    path.write_text(
        "meta:\n"
        "  config_version: 4\n"
        "  issuance_profile: {version: 1, mode: canonical}\n"
        "  client_id: testclient\n"
        "  database_name: testdb\n"
        "  owner_repo_name: daylily-tapdb\n"
        f"  domain_registry_path: {domain_registry}\n"
        f"  prefix_ownership_registry_path: {prefix_registry}\n"
        "target:\n"
        "  engine_type: aurora\n"
        "  region: us-east-1\n"
        "  aws_profile: test\n"
        "  stack_name: tapdb-dev\n"
        "  operator: {user: tapdb_operator, iam_auth: false}\n"
        "  ui_port: '8911'\n"
        "  domain_code: Z\n"
        "  user: tapdb_runtime\n"
        "  password: ''\n"
        "  database: tapdb_dev\n"
        "  schema_name: tapdb_testdb\n"
        "  cluster_identifier: dev\n"
        "  iam_auth: 'true'\n"
        "  ssl: verify-full\n"
        "  sslrootcert: /etc/tapdb/ca.pem\n"
        "safety:\n"
        "  safety_tier: shared\n"
        "  destructive_operations: blocked\n",
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def _namespaced(tmp_path: Path, args: list[str]) -> list[str]:
    cfg_path = _write_config(tmp_path / "tapdb-config.yaml")
    return ["--config", str(cfg_path), *args]


def _mock_stack_manager():
    mgr = MagicMock()
    mgr.create_stack.return_value = {
        "stack_name": "tapdb-dev",
        "stack_id": "arn:aws:cloudformation:us-east-1:123:stack/tapdb-dev/abc",
        "outputs": {
            "ClusterEndpoint": "tapdb-dev.cluster-xyz.us-east-1.rds.amazonaws.com",
            "ClusterPort": "5432",
            "SecretArn": "arn:aws:secretsmanager:us-east-1:123:secret:tapdb-dev",
        },
    }
    mgr.initiate_create_stack.return_value = {
        "stack_name": "tapdb-dev",
        "stack_id": "arn:aws:cloudformation:us-east-1:123:stack/tapdb-dev/abc",
        "vpc_id": "vpc-abc123",
    }
    mgr.delete_stack.return_value = {
        "stack_name": "tapdb-dev",
        "status": "DELETE_COMPLETE",
    }
    mgr.get_stack_status.return_value = {
        "stack_name": "tapdb-dev",
        "status": "CREATE_COMPLETE",
        "outputs": {
            "ClusterEndpoint": "tapdb-dev.cluster-xyz.us-east-1.rds.amazonaws.com",
            "ClusterPort": "5432",
        },
    }
    mgr.detect_existing_resources.return_value = {
        "tapdb-dev": {
            "status": "CREATE_COMPLETE",
            "outputs": {
                "ClusterEndpoint": "tapdb-dev.cluster-xyz.us-east-1.rds.amazonaws.com",
            },
            "tags": {"tapdb-cost-center": "global", "tapdb-project": "tapdb-us-east-1"},
        },
    }
    return mgr


def test_aurora_help(app=None):
    app = app or build_app()
    result = runner.invoke(app, ["aurora", "--help"])
    assert result.exit_code == 0
    out = _strip(result.output)
    assert "create" in out
    assert "delete" in out
    assert "status" in out
    assert "connect" in out
    assert "list" in out


def _create_args() -> list[str]:
    return [
        "aurora",
        "create",
        "--region",
        "us-east-1",
        "--stack-name",
        "tapdb-dev",
        "--cloudformation-role-arn",
        "arn:aws:iam::123456789012:role/dayhoff-cfn",
        "--vpc-id",
        "vpc-abc",
        "--subnet-id",
        "subnet-abc",
        "--subnet-id",
        "subnet-def",
        "--runner-security-group-id",
        "sg-abc",
        "--instance-class",
        "db.r6g.large",
        "--project",
        "tapdb-dev",
        "--cost-center",
        "testing",
    ]


@patch("daylily_tapdb.aurora.stack_manager.AuroraStackManager")
def test_create_success(mock_mgr_cls, tmp_path):
    mock_mgr = _mock_stack_manager()
    mock_mgr_cls.return_value = mock_mgr
    result = runner.invoke(build_app(), _namespaced(tmp_path, _create_args()))
    assert result.exit_code == 0, result.output
    mock_mgr_cls.assert_called_once_with(region="us-east-1", aws_profile="test")
    mock_mgr.create_stack.assert_called_once()
    mock_mgr.update_stack.assert_not_called()
    mock_mgr.get_stack_status.assert_not_called()
    config = mock_mgr.create_stack.call_args.args[0]
    assert config.cluster_identifier == "dev"
    assert config.stack_name == "tapdb-dev"
    assert (
        config.cloudformation_role_arn == "arn:aws:iam::123456789012:role/dayhoff-cfn"
    )
    assert config.engine_version == "18.6"
    assert config.vpc_id == "vpc-abc"
    assert config.subnet_ids == ("subnet-abc", "subnet-def")
    assert config.runner_security_group_id == "sg-abc"
    assert config.database == "tapdb_dev"
    assert config.operator_user == "tapdb_operator"
    assert config.runtime_user == "tapdb_runtime"


@pytest.mark.parametrize("cluster", [None, "existing-cluster-18"])
@pytest.mark.parametrize("writer", [None, "existing-writer-18"])
@patch("boto3.Session")
def test_create_existing_groups_independently(session, tmp_path, cluster, writer):
    cfn = session.return_value.client.return_value
    created = _mock_stack_manager().create_stack.return_value
    cfn.create_stack.return_value = {"StackId": created["stack_id"]}
    cfn.describe_stacks.return_value = {
        "Stacks": [
            {
                "StackStatus": "CREATE_COMPLETE",
                "Outputs": [
                    {"OutputKey": key, "OutputValue": value}
                    for key, value in created["outputs"].items()
                ],
            }
        ]
    }
    args = _create_args()
    if cluster is not None:
        args.extend(["--cluster-parameter-group-name", cluster])
    if writer is not None:
        args.extend(["--writer-parameter-group-name", writer])
    result = runner.invoke(build_app(), _namespaced(tmp_path, args))
    assert result.exit_code == 0, result.output
    session.return_value.client.assert_called_once_with("cloudformation")
    cfn.create_stack.assert_called_once()
    request = cfn.create_stack.call_args.kwargs
    groups = {
        p["ParameterKey"]: p["ParameterValue"]
        for p in request["Parameters"]
        if p["ParameterKey"].endswith("ParameterGroupName")
    }
    assert groups == {
        **({"ClusterParameterGroupName": cluster} if cluster is not None else {}),
        **({"WriterParameterGroupName": writer} if writer is not None else {}),
    }
    cfn.update_stack.assert_not_called()


@pytest.mark.parametrize(
    "flag", ["--cluster-parameter-group-name", "--writer-parameter-group-name"]
)
@patch("boto3.Session")
def test_invalid_group_stops_before_aws(session, tmp_path, flag):
    result = runner.invoke(
        build_app(), _namespaced(tmp_path, [*_create_args(), flag, "bad--name"])
    )
    assert result.exit_code == 1
    assert "parameter group name" in _strip(result.output)
    session.assert_not_called()


@pytest.mark.parametrize(
    "option", ["--vpc-id", "--subnet-id", "--runner-security-group-id"]
)
@patch("daylily_tapdb.aurora.stack_manager.AuroraStackManager")
def test_explicit_network_is_required(mock_mgr_cls, tmp_path, option):
    args = _create_args()
    i = args.index(option)
    del args[i : i + 2]
    result = runner.invoke(build_app(), _namespaced(tmp_path, args))
    assert result.exit_code != 0
    mock_mgr_cls.assert_not_called()


@pytest.mark.parametrize(
    "option", [["--publicly-accessible"], ["--cidr", "10.0.0.0/8"]]
)
@patch("daylily_tapdb.aurora.stack_manager.AuroraStackManager")
def test_no_public_or_cidr_switch(mock_mgr_cls, tmp_path, option):
    result = runner.invoke(build_app(), _namespaced(tmp_path, _create_args() + option))
    assert result.exit_code != 0
    mock_mgr_cls.assert_not_called()


@patch("daylily_tapdb.aurora.stack_manager.AuroraStackManager")
def test_create_failure(mock_mgr_cls, tmp_path):
    mock_mgr_cls.return_value.create_stack.side_effect = RuntimeError("boom")

    result = runner.invoke(build_app(), _namespaced(tmp_path, _create_args()))

    assert result.exit_code == 1
    assert "boom" in _strip(result.output)


@patch("boto3.Session")
@patch("daylily_tapdb.aurora.stack_manager.AuroraStackManager")
def test_delete_force(mock_mgr_cls, _mock_boto3_client, tmp_path):
    mock_mgr = _mock_stack_manager()
    mock_mgr_cls.return_value = mock_mgr

    result = runner.invoke(
        build_app(), _namespaced(tmp_path, ["aurora", "delete", "--force"])
    )

    assert result.exit_code == 0, result.output
    mock_mgr.delete_stack.assert_called_once_with("tapdb-dev", retain_networking=True)


@patch("daylily_tapdb.aurora.stack_manager.AuroraStackManager")
def test_status_json(mock_mgr_cls, tmp_path):
    mock_mgr = _mock_stack_manager()
    mock_mgr_cls.return_value = mock_mgr

    result = runner.invoke(
        build_app(), _namespaced(tmp_path, ["aurora", "status", "--json"])
    )

    assert result.exit_code == 0, result.output
    data = json.loads(_strip(result.output))
    assert data["status"] == "CREATE_COMPLETE"


@patch("daylily_tapdb.aurora.stack_manager.AuroraStackManager")
def test_connect_export(mock_mgr_cls, tmp_path):
    mock_mgr = _mock_stack_manager()
    mock_mgr_cls.return_value = mock_mgr

    result = runner.invoke(
        build_app(), _namespaced(tmp_path, ["aurora", "connect", "--export"])
    )

    assert result.exit_code == 0, result.output
    out = _strip(result.output)
    assert "export PGHOST=" in out
    assert "export PGDATABASE=tapdb_dev" in out


@patch("daylily_tapdb.aurora.stack_manager.AuroraStackManager")
def test_list_json(mock_mgr_cls):
    mock_mgr = _mock_stack_manager()
    mock_mgr_cls.return_value = mock_mgr

    result = runner.invoke(
        build_app(),
        ["aurora", "list", "--region", "us-east-1", "--aws-profile", "test", "--json"],
    )

    assert result.exit_code == 0
    data = json.loads(_strip(result.output))
    assert "tapdb-dev" in data


@patch("daylily_tapdb.aurora.stack_manager.AuroraStackManager")
def test_create_updates_explicit_target_config(mock_mgr_cls, tmp_path):
    cfg_path = _write_config(tmp_path / "tapdb-config.yaml")
    mock_mgr = _mock_stack_manager()
    mock_mgr_cls.return_value = mock_mgr

    result = runner.invoke(build_app(), ["--config", str(cfg_path), *_create_args()])

    assert result.exit_code == 0, result.output
    payload = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert payload["meta"]["config_version"] == 4
    assert "environments" not in payload
    assert payload["target"]["engine_type"] == "aurora"
    assert payload["target"]["host"].startswith("tapdb-dev.cluster-xyz")
    assert payload["target"]["cluster_identifier"] == "dev"
    assert payload["target"]["operator"]["secret_arn"].endswith(":secret:tapdb-dev")
    assert "secret_arn" not in payload["target"]
    assert payload["target"]["iam_auth"] == "true"
    assert payload["safety"]["destructive_operations"] == "blocked"


@patch("daylily_tapdb.aurora.stack_manager.AuroraStackManager")
def test_password_mode_uses_two_credentials(mock_mgr_cls, tmp_path):
    cfg_path = _write_config(tmp_path / "tapdb-config.yaml")
    payload = yaml.safe_load(cfg_path.read_text())
    payload["target"]["iam_auth"] = "false"
    cfg_path.write_text(yaml.safe_dump(payload))
    mgr = _mock_stack_manager()
    outputs = mgr.create_stack.return_value["outputs"]
    outputs["RuntimeSecretArn"] = "arn:aws:secretsmanager:us-east-1:123:secret:runtime"
    mock_mgr_cls.return_value = mgr
    result = runner.invoke(build_app(), ["--config", str(cfg_path), *_create_args()])
    assert result.exit_code == 0, result.output
    target = yaml.safe_load(cfg_path.read_text())["target"]
    assert target["operator"]["secret_arn"] == outputs["SecretArn"]
    assert target["secret_arn"] == outputs["RuntimeSecretArn"]
    assert target["iam_auth"] == "false"


@patch("daylily_tapdb.aurora.stack_manager.AuroraStackManager")
def test_background_returns_immediately(mock_mgr_cls, tmp_path):
    mock_mgr = _mock_stack_manager()
    mock_mgr_cls.return_value = mock_mgr

    result = runner.invoke(
        build_app(),
        _namespaced(tmp_path, [*_create_args(), "--background"]),
    )

    assert result.exit_code == 0, result.output
    out = _strip(result.output)
    assert "initiated" in out.lower()
    assert "aurora status" in out
    assert "bind-created" in out
    mock_mgr.initiate_create_stack.assert_called_once()
    mock_mgr.create_stack.assert_not_called()


@pytest.mark.parametrize("reader", [False, True])
def test_aurora_version_requires_writer(tmp_path, reader):
    cfg = {"engine_type": "aurora", "host": "writer.example", "database": "qa"}
    with (
        patch("daylily_tapdb.cli.db_config.get_db_config", return_value=cfg),
        patch("daylily_tapdb.runtime_principal.operator_connection") as connect,
        patch(
            "daylily_tapdb.sequence_fence.require_aurora_version", return_value="18.6.2"
        ) as version,
    ):
        connection = connect.return_value.__enter__.return_value
        connection.execute.return_value.scalar_one.return_value = reader
        result = runner.invoke(
            build_app(), _namespaced(tmp_path, ["aurora", "version"])
        )
        connect.assert_called_once_with(cfg, read_only=True)
        if reader:
            assert result.exit_code != 0
            version.assert_not_called()
        else:
            assert result.exit_code == 0, result.output
            assert "18.6.2" in result.output
            version.assert_called_once_with(connection)
