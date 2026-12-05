"""Template tests for the demo store stack: what is exposed, what the instance may do."""

import json
import re
from collections.abc import Mapping
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from stacks.demo_store_stack import (
    AGENT_ACTIONS,
    CLOUDFRONT_PREFIX_LIST,
    IMAGE_PARAMETER,
    REPO_DIR,
    STORE_FILES_DIR,
    DemoStoreStack,
    plugin_excludes,
)
from tests.support import deployed_context

# AWS-managed CloudFront policies, by their fixed ids.
CACHING_DISABLED = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
ALL_VIEWER = "216adef6-5c7f-47e4-b989-5492eafa07d3"


def _stack(**kwargs: Any) -> DemoStoreStack:
    return DemoStoreStack(cdk.App(context=deployed_context()), "TestDemoStore", **kwargs)


@pytest.fixture(scope="module")
def stack() -> DemoStoreStack:
    return _stack()


@pytest.fixture(scope="module")
def template(stack: DemoStoreStack) -> Template:
    return Template.from_stack(stack)


def _only(template: Template, resource_type: str) -> tuple[str, Mapping[str, Any]]:
    """The one resource of a type: its logical id and its definition."""
    found = template.find_resources(resource_type)
    assert len(found) == 1, f"expected one {resource_type}, found {sorted(found)}"
    logical_id, resource = next(iter(found.items()))
    return logical_id, resource


def test_stack_has_no_fixed_environment(stack: DemoStoreStack, template: Template) -> None:
    assert template.to_json()["Description"] == "Cobro Inmediato for WooCommerce: demo store"
    assert cdk.Token.is_unresolved(stack.account)
    assert cdk.Token.is_unresolved(stack.region)


# --- Network -----------------------------------------------------------------


def test_network_is_public_subnets_without_a_nat_gateway(template: Template) -> None:
    template.resource_count_is("AWS::EC2::Subnet", 2)
    template.resource_count_is("AWS::EC2::NatGateway", 0)
    template.resource_count_is("AWS::EC2::InternetGateway", 1)
    # The VPC's own security group, which nothing here uses, is emptied.
    template.resource_count_is("Custom::VpcRestrictDefaultSG", 1)


def _zone_of_the_instance(template: Template) -> Any:
    _, instance = _only(template, "AWS::EC2::Instance")
    subnet = template.to_json()["Resources"][instance["Properties"]["SubnetId"]["Ref"]]
    return subnet["Properties"]["AvailabilityZone"]


def test_instance_goes_to_the_first_zone_unless_told_otherwise(template: Template) -> None:
    assert _zone_of_the_instance(template) == {"Fn::Select": [0, {"Fn::GetAZs": ""}]}

    second = Template.from_stack(_stack(zone=2))
    assert _zone_of_the_instance(second) == {"Fn::Select": [1, {"Fn::GetAZs": ""}]}

    with pytest.raises(ValueError, match="zone must be one of"):
        _stack(zone=3)


def test_instance_is_reachable_from_cloudfront_only(template: Template) -> None:
    lookup_id, lookup = _only(template, "Custom::CloudFrontPrefixList")
    assert CLOUDFRONT_PREFIX_LIST in lookup["Properties"]["Create"]

    group_id, group = _only(template, "AWS::EC2::SecurityGroup")
    assert "SecurityGroupIngress" not in group["Properties"]
    _, ingress = _only(template, "AWS::EC2::SecurityGroupIngress")
    assert ingress["Properties"] == {
        "Description": "http from CloudFront",
        "GroupId": {"Fn::GetAtt": [group_id, "GroupId"]},
        "IpProtocol": "tcp",
        "FromPort": 80,
        "ToPort": 80,
        "SourcePrefixListId": {"Fn::GetAtt": [lookup_id, "PrefixLists.0.PrefixListId"]},
    }


def test_prefix_list_lookup_may_do_nothing_else(template: Template) -> None:
    template.has_resource_properties(
        "AWS::IAM::Policy",
        {
            "PolicyName": Match.string_like_regexp("CloudFrontAddresses"),
            "PolicyDocument": {
                "Statement": [
                    {
                        "Action": "ec2:DescribeManagedPrefixLists",
                        "Effect": "Allow",
                        "Resource": "*",
                    }
                ],
                "Version": "2012-10-17",
            },
        },
    )


# --- Instance ----------------------------------------------------------------


def test_instance_is_small_encrypted_and_has_no_way_in(template: Template) -> None:
    _, launch_template = _only(template, "AWS::EC2::LaunchTemplate")
    data = launch_template["Properties"]["LaunchTemplateData"]

    assert data["InstanceType"] == "t4g.small"
    assert data["BlockDeviceMappings"] == [
        {
            "DeviceName": "/dev/xvda",
            "Ebs": {
                "DeleteOnTermination": True,
                "Encrypted": True,
                "VolumeSize": 20,
                "VolumeType": "gp3",
            },
        }
    ]
    # No SSH key, and an empty script at launch: nothing that could change and replace
    # the instance. What it runs comes through the association.
    assert "KeyName" not in data
    assert data["UserData"] == {"Fn::Base64": "#!/bin/bash"}
    # Instance credentials need a session token and do not travel a second hop, which is
    # what keeps them from the containers.
    assert data["MetadataOptions"] == {"HttpTokens": "required", "HttpPutResponseHopLimit": 1}


def test_a_newer_image_or_template_never_replaces_the_instance(template: Template) -> None:
    template_id, launch_template = _only(template, "AWS::EC2::LaunchTemplate")
    image = launch_template["Properties"]["LaunchTemplateData"]["ImageId"]
    # EC2 resolves the image when it launches the instance. A template parameter of type
    # image id would be resolved on every deployment instead, and replace the instance.
    assert image == f"resolve:ssm:{IMAGE_PARAMETER}"
    assert IMAGE_PARAMETER.endswith("/al2023-ami-kernel-default-arm64")
    parameters = template.to_json().get("Parameters", {})
    assert not [name for name, spec in parameters.items() if "Image" in spec["Type"]]

    _, instance = _only(template, "AWS::EC2::Instance")
    assert "ImageId" not in instance["Properties"]
    assert instance["Properties"]["LaunchTemplate"] == {
        "LaunchTemplateId": {"Ref": template_id},
        "Version": {"Fn::GetAtt": [template_id, "DefaultVersionNumber"]},
    }


def test_instance_keeps_its_address(template: Template) -> None:
    instance_id, _ = _only(template, "AWS::EC2::Instance")
    template.has_resource_properties("AWS::EC2::EIP", {"Domain": "vpc"})
    template.has_resource_properties(
        "AWS::EC2::EIPAssociation", {"InstanceId": {"Ref": instance_id}}
    )


def test_instance_role_is_limited_to_what_provisioning_needs(template: Template) -> None:
    secret_id, _ = _only(template, "AWS::SecretsManager::Secret")
    roles = template.find_resources(
        "AWS::IAM::Role",
        {
            "Properties": {
                "AssumeRolePolicyDocument": {
                    "Statement": [
                        Match.object_like({"Principal": {"Service": "ec2.amazonaws.com"}})
                    ]
                }
            }
        },
    )
    assert len(roles) == 1
    role_id, role = next(iter(roles.items()))
    assert "ManagedPolicyArns" not in role["Properties"]
    assert "Policies" not in role["Properties"]

    policies = template.find_resources(
        "AWS::IAM::Policy", {"Properties": {"Roles": [{"Ref": role_id}]}}
    )
    assert len(policies) == 1
    statements = next(iter(policies.values()))["Properties"]["PolicyDocument"]["Statement"]
    by_sid = {statement["Sid"]: statement for statement in statements}
    assert set(by_sid) == {"SystemsManagerAgent", "ReadAdminPassword", "ReadRelease"}

    agent = by_sid["SystemsManagerAgent"]
    assert agent["Action"] == sorted(AGENT_ACTIONS)
    assert not [action for action in AGENT_ACTIONS if "*" in action or "Parameter" in action]
    assert {action.split(":")[0] for action in AGENT_ACTIONS} == {
        "ssm",
        "ssmmessages",
        "ec2messages",
    }

    assert by_sid["ReadAdminPassword"] == {
        "Sid": "ReadAdminPassword",
        "Effect": "Allow",
        "Action": "secretsmanager:GetSecretValue",
        "Resource": {"Ref": secret_id},
    }

    release = by_sid["ReadRelease"]
    assert release["Action"] == "s3:GetObject"
    objects = [json.dumps(resource) for resource in release["Resource"]]
    assert len(objects) == 3
    # Three objects by name, never the bucket of every CDK app's assets.
    assert all(re.search(r"/[0-9a-f]{64}\.zip\"", name) for name in objects)


# --- Secrets -----------------------------------------------------------------


def test_admin_password_is_generated_and_never_in_the_template(template: Template) -> None:
    _, secret = _only(template, "AWS::SecretsManager::Secret")
    assert secret["Properties"]["GenerateSecretString"] == {
        "PasswordLength": 32,
        "ExcludePunctuation": True,
    }
    assert "SecretString" not in secret["Properties"]
    # Nothing in the template asks CloudFormation to read the secret's value.
    assert "resolve:secretsmanager" not in json.dumps(template.to_json())


def test_outputs_name_the_secret_without_its_value(template: Template) -> None:
    secret_id, _ = _only(template, "AWS::SecretsManager::Secret")
    outputs = template.to_json()["Outputs"]
    assert set(outputs) == {"StoreUrl", "AdminUrl", "AdminPasswordSecretArn", "InstanceId"}
    assert outputs["AdminPasswordSecretArn"]["Value"] == {"Ref": secret_id}


# --- CloudFront --------------------------------------------------------------


def test_visitors_are_on_https_and_nothing_is_cached(template: Template) -> None:
    template.has_resource_properties(
        "AWS::CloudFront::Distribution",
        {
            "DistributionConfig": {
                "Enabled": True,
                "DefaultCacheBehavior": Match.object_like(
                    {
                        "ViewerProtocolPolicy": "redirect-to-https",
                        "CachePolicyId": CACHING_DISABLED,
                        "OriginRequestPolicyId": ALL_VIEWER,
                    }
                ),
                "Origins": [
                    Match.object_like(
                        {
                            "CustomOriginConfig": Match.object_like(
                                {"OriginProtocolPolicy": "http-only"}
                            )
                        }
                    )
                ],
            }
        },
    )
    template.resource_count_is("AWS::CloudFront::Distribution", 1)


def test_cloudfront_reaches_the_instance_by_the_name_of_its_address(template: Template) -> None:
    address_id, _ = _only(template, "AWS::EC2::EIP")
    _, distribution = _only(template, "AWS::CloudFront::Distribution")
    origin = distribution["Properties"]["DistributionConfig"]["Origins"][0]["DomainName"]

    assert template.to_json()["Conditions"] == {
        "InUsEast1": {"Fn::Equals": [{"Ref": "AWS::Region"}, "us-east-1"]}
    }
    assert origin == {
        "Fn::Join": [
            "",
            [
                "ec2-",
                {
                    "Fn::Join": [
                        "-",
                        {"Fn::Split": [".", {"Fn::GetAtt": [address_id, "PublicIp"]}]},
                    ]
                },
                ".",
                {
                    "Fn::If": [
                        "InUsEast1",
                        {"Fn::Join": ["", ["compute-1.", {"Ref": "AWS::URLSuffix"}]]},
                        {
                            "Fn::Join": [
                                "",
                                [{"Ref": "AWS::Region"}, ".compute.", {"Ref": "AWS::URLSuffix"}],
                            ]
                        },
                    ]
                },
            ],
        ]
    }


# --- Provisioning ------------------------------------------------------------


def test_deployment_waits_for_the_store_to_be_provisioned(template: Template) -> None:
    instance_id, _ = _only(template, "AWS::EC2::Instance")
    attachment_id, _ = _only(template, "AWS::EC2::EIPAssociation")
    _, association = _only(template, "AWS::SSM::Association")
    properties = association["Properties"]

    assert properties["Name"] == "AWS-RunShellScript"
    assert properties["Targets"] == [{"Key": "InstanceIds", "Values": [{"Ref": instance_id}]}]
    assert properties["WaitForSuccessTimeoutSeconds"] == 1800
    assert properties["Parameters"]["executionTimeout"] == ["1800"]
    # Run on create and on change only: no schedule.
    assert "ScheduleExpression" not in properties
    # After the address is attached, and with the role's permissions in place.
    assert attachment_id in association["DependsOn"]
    assert [name for name in association["DependsOn"] if "StoreRoleDefaultPolicy" in name]


def test_provisioning_commands_carry_the_release_and_no_secret(template: Template) -> None:
    secret_id, _ = _only(template, "AWS::SecretsManager::Secret")
    distribution_id, _ = _only(template, "AWS::CloudFront::Distribution")
    _, association = _only(template, "AWS::SSM::Association")
    commands = association["Properties"]["Parameters"]["commands"]
    text = json.dumps(commands)

    assert commands[0] == "set -eu"
    for part in ("store", "wordpress", "plugin"):
        assert f'python3 -m zipfile -e \\"$download\\" \\"$release/{part}\\"' in text
    assert len(re.findall(r"aws s3 cp --only-show-errors", text)) == 3
    assert re.search(r'release=\\"/opt/cobro-inmediato/releases/[0-9a-f]{16}\\"', text)

    # The last line hands over to the script, with the store's address and the secret's
    # ARN. The value of the secret is read on the instance, by the script.
    assert commands[-1] == {
        "Fn::Join": [
            "",
            [
                'COBRO_RELEASE_DIR="$release" COBRO_SITE_URL="https://',
                {"Fn::GetAtt": [distribution_id, "DomainName"]},
                '" COBRO_ADMIN_SECRET_ID="',
                {"Ref": secret_id},
                '" bash "$release/store/provision.sh"',
            ],
        ]
    }


# --- What the instance installs ----------------------------------------------


def test_plugin_is_installed_without_its_development_files() -> None:
    excludes = plugin_excludes()
    assert {"tests", "vendor", "composer.json", "node_modules"} <= set(excludes)
    assert not [pattern for pattern in excludes if pattern.startswith("#")]
    for needed in ("cobro-inmediato.php", "src", "assets", "languages", "readme.txt"):
        assert needed not in excludes


def test_demo_store_runs_the_images_of_the_local_store() -> None:
    def images(compose_file: str) -> set[str]:
        return set(re.findall(r"^\s+image: (\S+)$", compose_file, flags=re.MULTILINE))

    def woocommerce(compose_file: str) -> list[str]:
        return re.findall(r"COBRO_WOOCOMMERCE_VERSION:-([0-9.]+)\}", compose_file)

    demo = (STORE_FILES_DIR / "compose.yml").read_text(encoding="utf-8")
    local = (REPO_DIR / "docker" / "compose.yml").read_text(encoding="utf-8")

    assert images(demo)
    assert images(demo) <= images(local)
    assert len(woocommerce(demo)) == 1
    assert woocommerce(demo) == woocommerce(local)


def test_store_files_have_unix_line_endings() -> None:
    # They run on the instance as they are in the checkout: a carriage return breaks bash.
    for name in ("provision.sh", "cobro-store", "compose.yml"):
        assert b"\r" not in (STORE_FILES_DIR / name).read_bytes(), name
