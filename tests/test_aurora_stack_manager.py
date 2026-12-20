"""Tests for Aurora CloudFormation stack management (T4).

All boto3 CloudFormation calls are mocked — no live AWS required.
"""

from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

from daylily_tapdb.aurora.stack_manager import (
    AuroraStackManager,
    StackNotFoundError,
    _cfn_events_summary,
)
from tests.aurora_provisioning import provisioning_config

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def mock_cfn():
    """Return a MagicMock pretending to be a boto3 CloudFormation client."""
    return MagicMock()


@pytest.fixture()
def manager(mock_cfn):
    return AuroraStackManager(
        cfn_client=mock_cfn, region="us-east-1", aws_profile="test"
    )


@pytest.fixture()
def sample_config():
    return provisioning_config()


def _missing_stack():
    return ClientError(
        {"Error": {"Code": "ValidationError", "Message": "Stack test does not exist"}},
        "DescribeStacks",
    )


class TestConstructor:
    def test_accepts_injected_client(self, manager, mock_cfn):
        assert manager._cfn is mock_cfn

    @patch("boto3.Session")
    def test_create_only_needs_cloudformation(self, session, sample_config):
        mgr = AuroraStackManager(region="us-east-1", aws_profile="test")
        mgr.initiate_create_stack(sample_config)
        session.assert_called_once_with(profile_name="test", region_name="us-east-1")
        session.return_value.client.assert_called_once_with("cloudformation")

    def test_missing_boto3_raises_import_error(self):
        with patch.dict("sys.modules", {"boto3": None}):
            with pytest.raises(ImportError, match="boto3 is required"):
                AuroraStackManager(region="us-east-1", aws_profile="test")


# ---------------------------------------------------------------------------
# get_stack_status
# ---------------------------------------------------------------------------


class TestGetStackStatus:
    def test_returns_status_and_outputs(self, manager, mock_cfn):
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [
                {
                    "StackStatus": "CREATE_COMPLETE",
                    "Outputs": [
                        {
                            "OutputKey": "ClusterEndpoint",
                            "OutputValue": "my.ep.rds.amazonaws.com",
                        },
                        {
                            "OutputKey": "ClusterPort",
                            "OutputValue": "5432",
                        },
                    ],
                }
            ]
        }
        result = manager.get_stack_status("tapdb-test")
        assert result["status"] == "CREATE_COMPLETE"
        assert result["outputs"]["ClusterEndpoint"] == "my.ep.rds.amazonaws.com"
        assert result["outputs"]["ClusterPort"] == "5432"

    def test_raises_on_missing_stack(self, manager, mock_cfn):
        mock_cfn.describe_stacks.side_effect = _missing_stack()
        with pytest.raises(StackNotFoundError, match="not found"):
            manager.get_stack_status("nonexistent")

    def test_raises_on_empty_stacks_list(self, manager, mock_cfn):
        mock_cfn.describe_stacks.return_value = {"Stacks": []}
        with pytest.raises(RuntimeError, match="No status returned"):
            manager.get_stack_status("tapdb-empty")


# ---------------------------------------------------------------------------
# wait_for_stack
# ---------------------------------------------------------------------------


class TestWaitForStack:
    def test_returns_immediately_on_target_status(self, manager, mock_cfn):
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [{"StackStatus": "CREATE_COMPLETE", "Outputs": []}]
        }
        result = manager.wait_for_stack("tapdb-test", "CREATE_COMPLETE", timeout=5)
        assert result["status"] == "CREATE_COMPLETE"

    def test_returns_on_terminal_failure(self, manager, mock_cfn):
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [{"StackStatus": "CREATE_FAILED", "Outputs": []}]
        }
        result = manager.wait_for_stack("tapdb-test", "CREATE_COMPLETE", timeout=5)
        assert result["status"] == "CREATE_FAILED"

    def test_delete_complete_on_missing_stack(self, manager, mock_cfn):
        mock_cfn.describe_stacks.side_effect = _missing_stack()
        result = manager.wait_for_stack("tapdb-test", "DELETE_COMPLETE", timeout=5)
        assert result["status"] == "DELETE_COMPLETE"

    def test_permission_error_is_not_deletion_success(self, manager, mock_cfn):
        mock_cfn.describe_stacks.side_effect = RuntimeError("AccessDenied")
        with pytest.raises(RuntimeError, match="AccessDenied"):
            manager.wait_for_stack("tapdb-test", "DELETE_COMPLETE")

    @patch("daylily_tapdb.aurora.stack_manager.time.sleep")
    def test_timeout(self, mock_sleep, manager, mock_cfn):
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [{"StackStatus": "CREATE_IN_PROGRESS", "Outputs": []}]
        }
        manager.wait_for_stack("tapdb-test", "CREATE_COMPLETE", timeout=0)


# ------------------------------------------------------------------
# create_stack
# ------------------------------------------------------------------

_FAKE_STACK_ID = (
    "arn:aws:cloudformation:us-east-1:123456789012:stack/Dayhoff-test-cluster/abc"
)
_FAKE_SHORT_ID = "arn:aws:cf:us-east-1:123:stack/x/y"


class TestCreateStack:
    @patch("daylily_tapdb.aurora.stack_manager.time.sleep")
    def test_create_stack_success(
        self,
        mock_sleep,
        manager,
        mock_cfn,
        sample_config,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        mock_cfn.create_stack.return_value = {
            "StackId": _FAKE_STACK_ID,
        }
        ep = "ep.rds.amazonaws.com"
        secret = "arn:aws:sm:us-east-1:123:secret:pw"
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [
                {
                    "StackStatus": "CREATE_COMPLETE",
                    "Outputs": [
                        {
                            "OutputKey": "ClusterEndpoint",
                            "OutputValue": ep,
                        },
                        {
                            "OutputKey": "SecretArn",
                            "OutputValue": secret,
                        },
                    ],
                }
            ]
        }

        result = manager.create_stack(sample_config)

        assert result["stack_name"] == "Dayhoff-test-cluster"
        assert "arn:" in result["stack_id"]
        assert result["outputs"]["ClusterEndpoint"] == ep
        assert list(tmp_path.rglob("aurora-stacks.json")) == []

    @patch("daylily_tapdb.aurora.stack_manager.time.sleep")
    def test_create_stack_failure_raises(
        self,
        mock_sleep,
        manager,
        mock_cfn,
        sample_config,
    ):
        mock_cfn.create_stack.return_value = {
            "StackId": _FAKE_SHORT_ID,
        }
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [{"StackStatus": "CREATE_FAILED", "Outputs": []}]
        }
        mock_cfn.describe_stack_events.return_value = {
            "StackEvents": [],
        }

        with pytest.raises(RuntimeError, match="CREATE_FAILED"):
            manager.create_stack(sample_config)

    def test_create_stack_passes_correct_params(
        self,
        manager,
        mock_cfn,
        sample_config,
    ):
        mock_cfn.create_stack.return_value = {
            "StackId": _FAKE_SHORT_ID,
        }
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [{"StackStatus": "CREATE_COMPLETE", "Outputs": []}]
        }

        manager.create_stack(sample_config)

        call_kwargs = mock_cfn.create_stack.call_args[1]
        assert call_kwargs["StackName"] == "Dayhoff-test-cluster"
        assert call_kwargs["Capabilities"] == ["CAPABILITY_NAMED_IAM"]
        params = {
            p["ParameterKey"]: p["ParameterValue"] for p in call_kwargs["Parameters"]
        }
        assert params["EngineVersion"] == "18.6"
        assert params["ClusterIdentifier"] == sample_config.cluster_identifier
        assert params["VpcId"] == sample_config.vpc_id
        assert params["SubnetIds"] == "subnet-aaa,subnet-bbb"
        assert params["RunnerSecurityGroupId"] == sample_config.runner_security_group_id
        assert params["MasterUsername"] == sample_config.operator_user
        assert params["RuntimeUsername"] == sample_config.runtime_user
        assert params["RuntimeIAM"] == "false"
        assert params["DatabaseName"] == sample_config.database
        assert params["DeletionProtection"] == "true"
        assert "PubliclyAccessible" not in params
        assert "IngressCIDR" not in params
        assert "RoleARN" not in call_kwargs
        assert call_kwargs["DisableRollback"] is True

    def test_collision_never_updates_or_reuses(self, manager, mock_cfn, sample_config):
        mock_cfn.create_stack.side_effect = RuntimeError("AlreadyExistsException")
        with pytest.raises(RuntimeError, match="AlreadyExistsException"):
            manager.create_stack(sample_config)
        mock_cfn.update_stack.assert_not_called()
        mock_cfn.describe_stacks.assert_not_called()
        mock_cfn.delete_stack.assert_not_called()

    def test_region_mismatch(self, manager, mock_cfn, sample_config):
        with pytest.raises(ValueError, match="region"):
            manager.create_stack(replace(sample_config, region="eu-west-1"))
        mock_cfn.create_stack.assert_not_called()


class TestInitiateCreateStack:
    @pytest.mark.parametrize("cluster", [None, "existing-cluster-18"])
    @pytest.mark.parametrize("writer", [None, "existing-writer-18"])
    def test_creation_defaults_preserve_groups_on_parameter_updates(
        self, manager, mock_cfn, sample_config, cluster, writer
    ):
        cfg = replace(
            sample_config,
            cluster_parameter_group_name=cluster,
            writer_parameter_group_name=writer,
        )
        manager.initiate_create_stack(cfg)
        request = mock_cfn.create_stack.call_args.kwargs
        params = json.loads(request["TemplateBody"])["Parameters"]
        assert params["ClusterParameterGroupName"]["Default"] == (cluster or "")
        assert params["WriterParameterGroupName"]["Default"] == (writer or "")

    def test_group_failure_never_retries_without_requested_group(
        self, manager, mock_cfn, sample_config
    ):
        mock_cfn.create_stack.side_effect = RuntimeError(
            "parameter group does not exist"
        )
        cfg = replace(sample_config, cluster_parameter_group_name="missing-group")
        with pytest.raises(RuntimeError, match="parameter group does not exist"):
            manager.create_stack(cfg)
        mock_cfn.create_stack.assert_called_once()
        mock_cfn.update_stack.assert_not_called()

    def test_scoped_role_without_waiting(self, manager, mock_cfn, sample_config):
        mock_cfn.create_stack.return_value = {"StackId": _FAKE_STACK_ID}
        role_arn = "arn:aws:iam::123456789012:role/cfn/execution-role"
        config = replace(sample_config, cloudformation_role_arn=role_arn)
        result = manager.initiate_create_stack(config)
        assert result["stack_name"] == config.stack_name
        assert result["stack_id"] == _FAKE_STACK_ID
        assert result["vpc_id"] == config.vpc_id
        assert mock_cfn.create_stack.call_args.kwargs["RoleARN"] == role_arn
        mock_cfn.describe_stacks.assert_not_called()


class TestBindCreated:
    def test_resume_by_stack_arn_only(self, manager, mock_cfn):
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [
                {
                    "StackName": "Dayhoff-test-cluster",
                    "StackStatus": "CREATE_COMPLETE",
                    "Parameters": [
                        {"ParameterKey": "DatabaseName", "ParameterValue": "tapdb"}
                    ],
                    "Outputs": [{"OutputKey": "ClusterPort", "OutputValue": "5432"}],
                }
            ]
        }
        name, outputs = manager.created_stack(
            _FAKE_STACK_ID, identity={"DatabaseName": "tapdb"}
        )
        assert name == "Dayhoff-test-cluster"
        assert outputs == {"ClusterPort": "5432"}
        mock_cfn.describe_stacks.assert_called_once_with(StackName=_FAKE_STACK_ID)
        mock_cfn.create_stack.assert_not_called()
        mock_cfn.update_stack.assert_not_called()

    def test_name_or_wrong_region_cannot_select_a_stack(self, manager, mock_cfn):
        for stack in ("Dayhoff-test-cluster", _FAKE_STACK_ID.replace("east", "west")):
            with pytest.raises(ValueError, match="StackId"):
                manager.created_stack(stack, identity={"DatabaseName": "tapdb"})
        mock_cfn.describe_stacks.assert_not_called()

    def test_failed_or_different_stack_cannot_bind(self, manager, mock_cfn):
        stack = {"StackStatus": "CREATE_FAILED"}
        mock_cfn.describe_stacks.return_value = {"Stacks": [stack]}
        with pytest.raises(RuntimeError, match="CREATE_FAILED"):
            manager.created_stack(_FAKE_STACK_ID, identity={"DatabaseName": "tapdb"})
        stack["StackStatus"] = "CREATE_COMPLETE"
        with pytest.raises(ValueError, match="DatabaseName"):
            manager.created_stack(_FAKE_STACK_ID, identity={"DatabaseName": "tapdb"})


class TestUpdateStack:
    @pytest.mark.parametrize(
        "key", ["cluster_parameter_group_name", "writer_parameter_group_name"]
    )
    def test_group_selection_is_create_only(
        self, manager, mock_cfn, sample_config, key
    ):
        with pytest.raises(ValueError, match="only be selected at creation"):
            manager.update_stack(replace(sample_config, **{key: "other-group"}))
        mock_cfn.update_stack.assert_not_called()

    @patch("daylily_tapdb.aurora.stack_manager.time.sleep")
    def test_update_stack_success(self, mock_sleep, manager, mock_cfn, sample_config):
        mock_cfn.update_stack.return_value = {"StackId": _FAKE_STACK_ID}
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [
                {
                    "StackStatus": "UPDATE_COMPLETE",
                    "Outputs": [
                        {
                            "OutputKey": "ClusterEndpoint",
                            "OutputValue": "ep.rds.amazonaws.com",
                        }
                    ],
                }
            ]
        }

        result = manager.update_stack(sample_config)

        assert result["stack_name"] == "Dayhoff-test-cluster"
        assert result["status"] == "UPDATE_COMPLETE"
        call_kwargs = mock_cfn.update_stack.call_args[1]
        param_keys = {p["ParameterKey"] for p in call_kwargs["Parameters"]}
        assert "RunnerSecurityGroupId" in param_keys
        assert call_kwargs["UsePreviousTemplate"] is True
        assert "TemplateBody" not in call_kwargs
        assert "ClusterParameterGroupName" not in param_keys
        assert "WriterParameterGroupName" not in param_keys

    def test_update_stack_noop_returns_current_status(
        self, manager, mock_cfn, sample_config
    ):
        mock_cfn.update_stack.side_effect = Exception("No updates are to be performed.")
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [
                {
                    "StackStatus": "CREATE_COMPLETE",
                    "Outputs": [
                        {
                            "OutputKey": "ClusterEndpoint",
                            "OutputValue": "ep.rds.amazonaws.com",
                        }
                    ],
                }
            ]
        }

        result = manager.update_stack(sample_config)

        assert result["status"] == "CREATE_COMPLETE"
        assert result["outputs"]["ClusterEndpoint"] == "ep.rds.amazonaws.com"


# ------------------------------------------------------------------
# delete_stack
# ------------------------------------------------------------------


class TestDeleteStack:
    @patch("daylily_tapdb.aurora.stack_manager.time.sleep")
    def test_delete_with_retain_networking(self, mock_sleep, manager, mock_cfn):
        mock_cfn.describe_stacks.side_effect = _missing_stack()

        result = manager.delete_stack("tapdb-test", retain_networking=True)

        assert result["status"] == "DELETE_COMPLETE"
        call_kwargs = mock_cfn.delete_stack.call_args[1]
        assert "RetainResources" in call_kwargs
        assert "ClusterSecurityGroup" in call_kwargs["RetainResources"]

    @patch("daylily_tapdb.aurora.stack_manager.time.sleep")
    def test_delete_without_retain(self, mock_sleep, manager, mock_cfn):
        mock_cfn.describe_stacks.side_effect = _missing_stack()

        result = manager.delete_stack("tapdb-test", retain_networking=False)

        assert result["status"] == "DELETE_COMPLETE"
        call_kwargs = mock_cfn.delete_stack.call_args[1]
        assert "RetainResources" not in call_kwargs


# ---------------------------------------------------------------------------
# detect_existing_resources
# ---------------------------------------------------------------------------


class TestDetectExistingResources:
    def test_finds_tapdb_stacks(self, manager, mock_cfn):
        paginator = MagicMock()
        mock_cfn.get_paginator.return_value = paginator
        paginator.paginate.return_value = [
            {
                "StackSummaries": [
                    {"StackName": "tapdb-dev"},
                    {"StackName": "other-stack"},
                ]
            }
        ]
        mock_cfn.describe_stacks.return_value = {
            "Stacks": [
                {
                    "StackStatus": "CREATE_COMPLETE",
                    "Outputs": [],
                    "Tags": [
                        {"Key": "tapdb-project", "Value": "tapdb-us-east-1"},
                    ],
                }
            ]
        }

        result = manager.detect_existing_resources()

        assert "tapdb-dev" in result
        assert "other-stack" not in result
        assert result["tapdb-dev"]["status"] == "CREATE_COMPLETE"

    def test_empty_when_no_stacks(self, manager, mock_cfn):
        paginator = MagicMock()
        mock_cfn.get_paginator.return_value = paginator
        paginator.paginate.return_value = [{"StackSummaries": []}]

        result = manager.detect_existing_resources()
        assert result == {}


# ---------------------------------------------------------------------------
# CFN events summary
# ---------------------------------------------------------------------------


class TestCfnEventsSummary:
    def test_formats_events(self):
        client = MagicMock()
        client.describe_stack_events.return_value = {
            "StackEvents": [
                {
                    "Timestamp": "2026-01-01T00:00:00Z",
                    "LogicalResourceId": "AuroraCluster",
                    "ResourceStatus": "CREATE_FAILED",
                    "ResourceStatusReason": "Limit exceeded",
                },
            ]
        }
        summary = _cfn_events_summary(client, "tapdb-test")
        assert "AuroraCluster" in summary
        assert "CREATE_FAILED" in summary
        assert "Limit exceeded" in summary

    def test_handles_exception(self):
        client = MagicMock()
        client.describe_stack_events.side_effect = Exception("boom")
        summary = _cfn_events_summary(client, "tapdb-test")
        assert "unable to retrieve" in summary
