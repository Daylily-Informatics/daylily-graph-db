"""Tests for Aurora PostgreSQL CloudFormation template generator."""

from __future__ import annotations

import json

import pytest

from daylily_tapdb.aurora.cfn_template import generate_template, save_template


@pytest.fixture
def template():
    """Generate a fresh template dict."""
    return generate_template()


# --- Structure ---


class TestTemplateStructure:
    def test_has_format_version(self, template):
        assert template["AWSTemplateFormatVersion"] == "2010-09-09"

    def test_has_description(self, template):
        assert "Aurora PostgreSQL" in template["Description"]

    def test_has_parameters(self, template):
        assert "Parameters" in template

    def test_has_resources(self, template):
        assert "Resources" in template

    def test_has_outputs(self, template):
        assert "Outputs" in template

    def test_has_conditions(self, template):
        assert "RuntimeUsesIAM" in template["Conditions"]
        assert "RuntimeUsesPassword" in template["Conditions"]
        assert "IsDeletionProtectionEnabled" in template["Conditions"]


# --- Parameters ---

REQUIRED_PARAMS = [
    "ClusterIdentifier",
    "InstanceClass",
    "EngineVersion",
    "VpcId",
    "SubnetIds",
    "MasterUsername",
    "DatabaseName",
    "RunnerSecurityGroupId",
    "RuntimeUsername",
    "RuntimeIAM",
    "CostCenter",
    "Project",
    "DeletionProtection",
]


class TestParameters:
    @pytest.mark.parametrize("param", REQUIRED_PARAMS)
    def test_required_parameter_exists(self, template, param):
        assert param in template["Parameters"]

    def test_no_implicit_network_or_instance(self, template):
        for key in ("VpcId", "SubnetIds", "RunnerSecurityGroupId", "InstanceClass"):
            assert "Default" not in template["Parameters"][key]

    def test_engine_selection(self, template):
        parameter = template["Parameters"]["EngineVersion"]
        assert parameter["Default"] == "18.6"
        assert parameter["AllowedValues"] == ["18.6"]
        assert "18.6.2" in parameter["Description"]

    def test_explicit_ids_do_not_require_deploy_role_lookups(self, template):
        params = template["Parameters"]
        assert params["VpcId"]["Type"] == "String"
        assert params["RunnerSecurityGroupId"]["Type"] == "String"
        assert params["SubnetIds"]["Type"] == "CommaDelimitedList"


# --- Resources ---

REQUIRED_RESOURCES = [
    "DBSubnetGroup",
    "ClusterSecurityGroup",
    "MasterSecret",
    "RuntimeSecret",
    "AuroraCluster",
    "WriterInstance",
    "DatabaseIAMPolicy",
]


class TestResources:
    @pytest.mark.parametrize(
        "resource,property_name,scope",
        [
            ("AuroraCluster", "DBClusterParameterGroupName", "Cluster"),
            ("WriterInstance", "DBParameterGroupName", "Writer"),
        ],
    )
    def test_references_only_the_selected_existing_group(
        self, template, resource, property_name, scope
    ):
        key = f"{scope}ParameterGroupName"
        condition = f"Has{scope}ParameterGroup"
        assert template["Parameters"][key]["Default"] == ""
        assert template["Conditions"][condition] == {
            "Fn::Not": [{"Fn::Equals": [{"Ref": key}, ""]}]
        }
        assert template["Resources"][resource]["Properties"][property_name] == {
            "Fn::If": [condition, {"Ref": key}, {"Ref": "AWS::NoValue"}]
        }
        assert all(
            entry["Type"]
            not in {"AWS::RDS::DBParameterGroup", "AWS::RDS::DBClusterParameterGroup"}
            for entry in template["Resources"].values()
        )

    @pytest.mark.parametrize("resource", REQUIRED_RESOURCES)
    def test_required_resource_exists(self, template, resource):
        assert resource in template["Resources"]

    def test_subnet_group_type(self, template):
        r = template["Resources"]["DBSubnetGroup"]
        assert r["Type"] == "AWS::RDS::DBSubnetGroup"

    def test_subnet_group_uses_ref(self, template):
        """SubnetIds must use Ref (not Fn::ImportValue)."""
        props = template["Resources"]["DBSubnetGroup"]["Properties"]
        assert props["SubnetIds"] == {"Ref": "SubnetIds"}
        assert props["DBSubnetGroupName"] == {"Fn::Sub": "${ClusterIdentifier}-private"}
        assert "ImportValue" not in json.dumps(props)

    def test_security_group_type(self, template):
        r = template["Resources"]["ClusterSecurityGroup"]
        assert r["Type"] == "AWS::EC2::SecurityGroup"

    def test_security_group_ingress_port(self, template):
        sg = template["Resources"]["ClusterSecurityGroup"]["Properties"]
        assert sg["VpcId"] == {"Ref": "VpcId"}
        assert sg["SecurityGroupIngress"] == [
            {
                "IpProtocol": "tcp",
                "FromPort": 5432,
                "ToPort": 5432,
                "SourceSecurityGroupId": {"Ref": "RunnerSecurityGroupId"},
            }
        ]
        cluster = template["Resources"]["AuroraCluster"]["Properties"]
        assert cluster["VpcSecurityGroupIds"] == [
            {"Fn::GetAtt": ["ClusterSecurityGroup", "GroupId"]}
        ]

    def test_secret_type(self, template):
        r = template["Resources"]["MasterSecret"]
        assert r["Type"] == "AWS::SecretsManager::Secret"

    def test_master_is_separate_from_runtime(self, template):
        resources = template["Resources"]
        props = resources["AuroraCluster"]["Properties"]
        assert props["MasterUsername"] == {"Ref": "MasterUsername"}
        assert "${MasterSecret}" in props["MasterUserPassword"]["Fn::Sub"]
        assert resources["RuntimeSecret"]["Condition"] == "RuntimeUsesPassword"
        assert resources["DatabaseIAMPolicy"]["Condition"] == "RuntimeUsesIAM"
        outputs = template["Outputs"]
        assert outputs["SecretArn"]["Value"] == {"Ref": "MasterSecret"}
        assert outputs["RuntimeSecretArn"]["Value"] == {"Ref": "RuntimeSecret"}
        assert outputs["RuntimeSecretArn"]["Condition"] == "RuntimeUsesPassword"
        assert outputs["DatabaseIAMPolicyArn"]["Condition"] == "RuntimeUsesIAM"

    def test_cluster_engine(self, template):
        props = template["Resources"]["AuroraCluster"]["Properties"]
        assert props["Engine"] == "aurora-postgresql"

    def test_cluster_iam_auth_selected(self, template):
        props = template["Resources"]["AuroraCluster"]["Properties"]
        assert props["EnableIAMDatabaseAuthentication"] == {
            "Fn::If": ["RuntimeUsesIAM", True, False]
        }

    def test_cluster_storage_encrypted(self, template):
        props = template["Resources"]["AuroraCluster"]["Properties"]
        assert props["StorageEncrypted"] is True

    def test_writer_instance_engine(self, template):
        props = template["Resources"]["WriterInstance"]["Properties"]
        assert props["Engine"] == "aurora-postgresql"

    def test_writer_is_always_private(self, template):
        props = template["Resources"]["WriterInstance"]["Properties"]
        assert props["PubliclyAccessible"] is False

    def test_cluster_deletion_protection_uses_condition(self, template):
        props = template["Resources"]["AuroraCluster"]["Properties"]
        dp = props["DeletionProtection"]
        assert dp == {"Fn::If": ["IsDeletionProtectionEnabled", True, False]}

    def test_no_public_or_cidr_parameters(self, template):
        assert "PubliclyAccessible" not in template["Parameters"]
        assert "IngressCIDR" not in template["Parameters"]
        assert "CidrIp" not in json.dumps(template)

    def test_deletion_protection_default_true(self, template):
        assert template["Parameters"]["DeletionProtection"]["Default"] == "true"

    def test_iam_policy_type(self, template):
        r = template["Resources"]["DatabaseIAMPolicy"]
        assert r["Type"] == "AWS::IAM::ManagedPolicy"

    def test_iam_policy_has_rds_connect_action(self, template):
        policy = template["Resources"]["DatabaseIAMPolicy"]["Properties"]
        stmt = policy["PolicyDocument"]["Statement"][0]
        assert stmt["Action"] == "rds-db:connect"
        assert stmt["Effect"] == "Allow"

    def test_iam_policy_resource_uses_cluster_resource_id(self, template):
        policy = template["Resources"]["DatabaseIAMPolicy"]["Properties"]
        resource = policy["PolicyDocument"]["Statement"][0]["Resource"]
        assert "Fn::Sub" in resource
        assert "DBClusterResourceId" in resource["Fn::Sub"]
        assert resource["Fn::Sub"].endswith("/${RuntimeUsername}")


# --- Tags ---

TAGGED_RESOURCES = [
    "DBSubnetGroup",
    "ClusterSecurityGroup",
    "MasterSecret",
    "RuntimeSecret",
    "AuroraCluster",
    "WriterInstance",
]


class TestTags:
    @pytest.mark.parametrize("resource", TAGGED_RESOURCES)
    def test_resource_has_tags(self, template, resource):
        props = template["Resources"][resource]["Properties"]
        assert "Tags" in props
        tag_keys = [t["Key"] for t in props["Tags"]]
        assert "tapdb-cost-center" in tag_keys
        assert "tapdb-project" in tag_keys


# --- Outputs ---


class TestOutputs:
    def test_cluster_endpoint_output(self, template):
        assert "ClusterEndpoint" in template["Outputs"]

    def test_secret_arn_output(self, template):
        assert "SecretArn" in template["Outputs"]

    def test_security_group_id_output(self, template):
        assert "SecurityGroupId" in template["Outputs"]

    def test_database_iam_policy_arn_output(self, template):
        assert "DatabaseIAMPolicyArn" in template["Outputs"]
        out = template["Outputs"]["DatabaseIAMPolicyArn"]
        assert out["Value"] == {"Ref": "DatabaseIAMPolicy"}


# --- Serialization ---


class TestSerialization:
    def test_template_is_json_serializable(self, template):
        result = json.dumps(template, indent=2)
        assert len(result) > 100

    def test_save_template(self, tmp_path):
        out = tmp_path / "test-template.json"
        result = save_template(out)
        assert result == out
        assert out.exists()
        data = json.loads(out.read_text())
        assert "Resources" in data
        assert "AuroraCluster" in data["Resources"]
