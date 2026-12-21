"""CloudFormation template for a private Aurora PostgreSQL writer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from daylily_tapdb.aurora.config import PARAMETER_GROUP_NAME_PATTERN
from daylily_tapdb.postgres_versions import AURORA_VERSION, POSTGRES_VERSION


def _group_parameter(scope: str) -> dict[str, Any]:
    return {
        "Type": "String",
        "Description": f"Optional existing Aurora {scope} parameter group name",
        "Default": "",
        "MaxLength": 255,
        "AllowedPattern": f"(?:{PARAMETER_GROUP_NAME_PATTERN})?",
    }


def _parameters() -> dict[str, Any]:
    return {
        "ClusterIdentifier": {"Type": "String"},
        "InstanceClass": {"Type": "String"},
        "ClusterParameterGroupName": _group_parameter("cluster"),
        "WriterParameterGroupName": _group_parameter("writer instance"),
        "EngineVersion": {
            "Type": "String",
            "Default": POSTGRES_VERSION,
            "AllowedValues": [POSTGRES_VERSION],
            "Description": (
                f"PostgreSQL engine for Aurora {AURORA_VERSION} qualification"
            ),
        },
        # Explicit IDs keep lookup privileges out of the deploying principal.
        "VpcId": {"Type": "String", "AllowedPattern": "vpc-[0-9a-f]+"},
        "SubnetIds": {
            "Type": "CommaDelimitedList",
            "AllowedPattern": "subnet-[0-9a-f]+",
            "Description": "Explicit private DB subnets in separate Availability Zones",
        },
        "RunnerSecurityGroupId": {
            "Type": "String",
            "AllowedPattern": "sg-[0-9a-f]+",
            "Description": "Dedicated EC2 runner security group in this VPC",
        },
        "DatabaseName": {"Type": "String"},
        "MasterUsername": {"Type": "String"},
        "RuntimeUsername": {"Type": "String"},
        "RuntimeIAM": {"Type": "String", "AllowedValues": ["true", "false"]},
        "DeletionProtection": {
            "Type": "String",
            "Default": "true",
            "AllowedValues": ["true", "false"],
        },
        "CostCenter": {"Type": "String", "MinLength": 1},
        "Project": {"Type": "String", "MinLength": 1},
    }


def _secret(
    role: str, username_parameter: str, tags: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "Type": "AWS::SecretsManager::Secret",
        "Properties": {
            "Name": {"Fn::Sub": "${ClusterIdentifier}-" + role + "-password"},
            "GenerateSecretString": {
                "SecretStringTemplate": {
                    "Fn::Sub": json.dumps({"username": "${" + username_parameter + "}"})
                },
                "GenerateStringKey": "password",
                "PasswordLength": 32,
                "ExcludeCharacters": '"@/\\',
            },
            "Tags": tags,
        },
    }


def _resources() -> dict[str, Any]:
    tags: list[dict[str, Any]] = [
        {"Key": "tapdb-cost-center", "Value": {"Ref": "CostCenter"}},
        {"Key": "tapdb-project", "Value": {"Ref": "Project"}},
    ]
    return {
        "DBSubnetGroup": {
            "Type": "AWS::RDS::DBSubnetGroup",
            "Properties": {
                "DBSubnetGroupName": {"Fn::Sub": "${ClusterIdentifier}-private"},
                "DBSubnetGroupDescription": {
                    "Fn::Sub": "Subnet group for ${ClusterIdentifier}"
                },
                "SubnetIds": {"Ref": "SubnetIds"},
                "Tags": tags,
            },
        },
        "ClusterSecurityGroup": {
            "Type": "AWS::EC2::SecurityGroup",
            "Properties": {
                "GroupName": {"Fn::Sub": "${ClusterIdentifier}-database"},
                "GroupDescription": {
                    "Fn::Sub": "Private Aurora writer for ${ClusterIdentifier}"
                },
                "VpcId": {"Ref": "VpcId"},
                "SecurityGroupIngress": [
                    {
                        "IpProtocol": "tcp",
                        "FromPort": 5432,
                        "ToPort": 5432,
                        "SourceSecurityGroupId": {"Ref": "RunnerSecurityGroupId"},
                    }
                ],
                "Tags": tags,
            },
        },
        "MasterSecret": _secret("master", "MasterUsername", tags),
        "RuntimeSecret": {
            "Condition": "RuntimeUsesPassword",
            **_secret("runtime", "RuntimeUsername", tags),
        },
        "AuroraCluster": {
            "Type": "AWS::RDS::DBCluster",
            "DeletionPolicy": "Snapshot",
            "Properties": {
                "DBClusterIdentifier": {"Ref": "ClusterIdentifier"},
                "Engine": "aurora-postgresql",
                "EngineVersion": {"Ref": "EngineVersion"},
                "DBClusterParameterGroupName": {
                    "Fn::If": [
                        "HasClusterParameterGroup",
                        {"Ref": "ClusterParameterGroupName"},
                        {"Ref": "AWS::NoValue"},
                    ]
                },
                "DatabaseName": {"Ref": "DatabaseName"},
                "MasterUsername": {"Ref": "MasterUsername"},
                "MasterUserPassword": {
                    "Fn::Sub": (
                        "{{resolve:secretsmanager:${MasterSecret}:SecretString:password}}"
                    )
                },
                "DBSubnetGroupName": {"Ref": "DBSubnetGroup"},
                "VpcSecurityGroupIds": [
                    {"Fn::GetAtt": ["ClusterSecurityGroup", "GroupId"]}
                ],
                "EnableIAMDatabaseAuthentication": {
                    "Fn::If": ["RuntimeUsesIAM", True, False]
                },
                "StorageEncrypted": True,
                "DeletionProtection": {
                    "Fn::If": ["IsDeletionProtectionEnabled", True, False]
                },
                "Tags": tags,
            },
        },
        "WriterInstance": {
            "Type": "AWS::RDS::DBInstance",
            "Properties": {
                "DBClusterIdentifier": {"Ref": "AuroraCluster"},
                "DBInstanceIdentifier": {"Fn::Sub": "${ClusterIdentifier}-writer"},
                "DBInstanceClass": {"Ref": "InstanceClass"},
                "DBParameterGroupName": {
                    "Fn::If": [
                        "HasWriterParameterGroup",
                        {"Ref": "WriterParameterGroupName"},
                        {"Ref": "AWS::NoValue"},
                    ]
                },
                "Engine": "aurora-postgresql",
                "PubliclyAccessible": False,
                "Tags": tags,
            },
        },
        "DatabaseIAMPolicy": {
            "Type": "AWS::IAM::ManagedPolicy",
            "Condition": "RuntimeUsesIAM",
            "Properties": {
                "ManagedPolicyName": {
                    "Fn::Sub": "tapdb-${ClusterIdentifier}-rds-connect"
                },
                "PolicyDocument": {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Action": "rds-db:connect",
                            "Resource": {
                                "Fn::Sub": (
                                    "arn:${AWS::Partition}:rds-db:${AWS::Region}:"
                                    "${AWS::AccountId}:dbuser:"
                                    "${AuroraCluster.DBClusterResourceId}"
                                    "/${RuntimeUsername}"
                                )
                            },
                        }
                    ],
                },
            },
        },
    }


def _outputs() -> dict[str, Any]:
    return {
        "ClusterEndpoint": {
            "Value": {"Fn::GetAtt": ["AuroraCluster", "Endpoint.Address"]},
        },
        "ClusterPort": {
            "Value": {"Fn::GetAtt": ["AuroraCluster", "Endpoint.Port"]},
        },
        "ClusterArn": {"Value": {"Fn::GetAtt": ["AuroraCluster", "DBClusterArn"]}},
        "ClusterResourceId": {
            "Value": {"Fn::GetAtt": ["AuroraCluster", "DBClusterResourceId"]},
        },
        "SecretArn": {
            "Description": "Operator credential for the new database",
            "Value": {"Ref": "MasterSecret"},
        },
        "RuntimeSecretArn": {
            "Condition": "RuntimeUsesPassword",
            "Value": {"Ref": "RuntimeSecret"},
        },
        "SecurityGroupId": {
            "Value": {"Fn::GetAtt": ["ClusterSecurityGroup", "GroupId"]},
        },
        "DatabaseIAMPolicyArn": {
            "Condition": "RuntimeUsesIAM",
            "Value": {"Ref": "DatabaseIAMPolicy"},
        },
    }


def generate_template() -> dict[str, Any]:
    """Generate the private, create-only Aurora PostgreSQL stack."""
    return {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": "Private Aurora PostgreSQL cluster for TapDB",
        "Conditions": {
            "HasClusterParameterGroup": {
                "Fn::Not": [{"Fn::Equals": [{"Ref": "ClusterParameterGroupName"}, ""]}]
            },
            "HasWriterParameterGroup": {
                "Fn::Not": [{"Fn::Equals": [{"Ref": "WriterParameterGroupName"}, ""]}]
            },
            "RuntimeUsesIAM": {"Fn::Equals": [{"Ref": "RuntimeIAM"}, "true"]},
            "RuntimeUsesPassword": {"Fn::Equals": [{"Ref": "RuntimeIAM"}, "false"]},
            "IsDeletionProtectionEnabled": {
                "Fn::Equals": [{"Ref": "DeletionProtection"}, "true"]
            },
        },
        "Parameters": _parameters(),
        "Resources": _resources(),
        "Outputs": _outputs(),
    }


def save_template(output_path: str | Path | None = None) -> Path:
    """Write the generated template as JSON."""
    if output_path is None:
        output_path = Path(__file__).parent / "templates" / "aurora-postgres.json"
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(generate_template(), indent=2) + "\n")
    return output_path
