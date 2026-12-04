"""Template tests for the backend stack: structure and security-relevant properties."""

from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from stacks.backend_code import load_deployment
from stacks.backend_stack import BackendStack
from stacks.credentials_key import ADMIN_ACTIONS
from tests.support import TEST_CONTEXT


def _stack(**kwargs: Any) -> BackendStack:
    return BackendStack(cdk.App(context=TEST_CONTEXT), "TestBackend", **kwargs)


@pytest.fixture(scope="module")
def stack() -> BackendStack:
    return _stack()


@pytest.fixture(scope="module")
def template(stack: BackendStack) -> Template:
    return Template.from_stack(stack)


def test_stack_has_no_fixed_environment(stack: BackendStack, template: Template) -> None:
    assert template.to_json()["Description"] == "Cobro Inmediato for WooCommerce: payment backend"
    assert cdk.Token.is_unresolved(stack.account)
    assert cdk.Token.is_unresolved(stack.region)


# --- Table -------------------------------------------------------------------


def test_table_matches_the_deployment_description(template: Template) -> None:
    table = load_deployment().table
    index = table.indexes[0]

    template.resource_count_is("AWS::DynamoDB::GlobalTable", 1)
    template.has_resource_properties(
        "AWS::DynamoDB::GlobalTable",
        {
            "BillingMode": "PAY_PER_REQUEST",
            "KeySchema": [
                {"AttributeName": table.partition_key, "KeyType": "HASH"},
                {"AttributeName": table.sort_key, "KeyType": "RANGE"},
            ],
            "TimeToLiveSpecification": {"AttributeName": table.ttl_attribute, "Enabled": True},
            "GlobalSecondaryIndexes": [
                {
                    "IndexName": index.name,
                    "KeySchema": [
                        {"AttributeName": index.partition_key, "KeyType": "HASH"},
                        {"AttributeName": index.sort_key, "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "KEYS_ONLY"},
                }
            ],
        },
    )


def test_table_has_point_in_time_recovery_and_deletion_protection(template: Template) -> None:
    template.has_resource_properties(
        "AWS::DynamoDB::GlobalTable",
        {
            "Replicas": [
                Match.object_like(
                    {
                        "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": True},
                        "DeletionProtectionEnabled": True,
                    }
                )
            ]
        },
    )


def test_data_survives_stack_deletion_by_default(template: Template) -> None:
    for resource_type in ("AWS::DynamoDB::GlobalTable", "AWS::KMS::Key"):
        template.has_resource(
            resource_type, {"DeletionPolicy": "Retain", "UpdateReplacePolicy": "Retain"}
        )


def test_throwaway_deployments_can_delete_their_data() -> None:
    template = Template.from_stack(_stack(retain_data=False))

    for resource_type in ("AWS::DynamoDB::GlobalTable", "AWS::KMS::Key"):
        template.has_resource(resource_type, {"DeletionPolicy": "Delete"})
    template.has_resource_properties(
        "AWS::DynamoDB::GlobalTable",
        {"Replicas": [Match.object_like({"DeletionProtectionEnabled": False})]},
    )


# --- Encryption key ----------------------------------------------------------


def test_credentials_key_rotates(template: Template) -> None:
    template.resource_count_is("AWS::KMS::Key", 1)
    template.has_resource_properties(
        "AWS::KMS::Key", {"EnableKeyRotation": True, "PendingWindowInDays": 30}
    )


def test_no_function_can_use_the_credentials_key_yet(template: Template) -> None:
    """Until a function is named, the key policy holds its two fixed statements alone.

    ``test_credentials_key.py`` covers them and what naming a function adds.
    """
    keys = template.find_resources("AWS::KMS::Key")
    statements = next(iter(keys.values()))["Properties"]["KeyPolicy"]["Statement"]

    assert [statement["Sid"] for statement in statements] == [
        "AccountAdministersTheKey",
        "BreakGlassDecrypts",
    ]
    assert sorted(statements[0]["Action"]) == sorted(ADMIN_ACTIONS)
    for policy in template.find_resources("AWS::IAM::Policy").values():
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]:
            actions = statement["Action"]
            actions = [actions] if isinstance(actions, str) else actions

            assert not any(action.startswith("kms:") for action in actions)


def test_break_glass_role_reads_store_items_and_nothing_else(
    stack: BackendStack, template: Template
) -> None:
    policies = {
        logical_id: policy
        for logical_id, policy in template.find_resources("AWS::IAM::Policy").items()
        if "BreakGlass" in logical_id
    }

    assert len(policies) == 1
    statements = next(iter(policies.values()))["Properties"]["PolicyDocument"]["Statement"]
    assert statements == [
        {
            "Sid": "ReadStoreItems",
            "Effect": "Allow",
            "Action": "dynamodb:GetItem",
            "Resource": stack.resolve(stack.table.table_arn),
            "Condition": {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["STORE#*"]}},
        }
    ]


def test_break_glass_principals_reach_the_trust_policy() -> None:
    operator = "arn:aws:iam::111122223333:role/on-call"
    template = Template.from_stack(_stack(break_glass_principals=[operator]))

    roles = {
        logical_id: role
        for logical_id, role in template.find_resources("AWS::IAM::Role").items()
        if "BreakGlass" in logical_id
    }
    trust = next(iter(roles.values()))["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert [statement["Principal"] for statement in trust] == [{"AWS": operator}]


def test_credentials_key_alias_carries_the_stack_name(template: Template) -> None:
    template.has_resource_properties(
        "AWS::KMS::Alias", {"AliasName": "alias/TestBackend/store-credentials"}
    )


# --- HTTP API ----------------------------------------------------------------


def test_api_is_throttled_and_logs_access(template: Template) -> None:
    template.has_resource_properties(
        "AWS::ApiGatewayV2::Stage",
        {
            "StageName": "$default",
            "AutoDeploy": True,
            "DefaultRouteSettings": {"ThrottlingRateLimit": 50, "ThrottlingBurstLimit": 100},
            "AccessLogSettings": Match.object_like(
                {"Format": Match.string_like_regexp("requestId")}
            ),
        },
    )


def test_access_log_format_leaves_out_headers_query_and_body(template: Template) -> None:
    stages = template.find_resources("AWS::ApiGatewayV2::Stage")
    log_format = next(iter(stages.values()))["Properties"]["AccessLogSettings"]["Format"]

    for forbidden in ("header", "querystring", "body", "$context.path"):
        assert forbidden not in log_format.lower()


def test_every_described_route_exists_and_nothing_else(template: Template) -> None:
    routes = template.find_resources("AWS::ApiGatewayV2::Route")
    route_keys = sorted(route["Properties"]["RouteKey"] for route in routes.values())

    assert route_keys == sorted(f"{r.method} {r.path}" for r in load_deployment().routes)
    template.has_resource_properties(
        "AWS::ApiGatewayV2::Route", {"RouteKey": "GET /v1/health", "AuthorizationType": "NONE"}
    )


def test_api_has_no_cors_configuration(template: Template) -> None:
    template.has_resource_properties(
        "AWS::ApiGatewayV2::Api", {"CorsConfiguration": Match.absent()}
    )


# --- Functions ---------------------------------------------------------------


def test_functions_run_python_313_on_arm64(template: Template) -> None:
    functions = template.find_resources("AWS::Lambda::Function")

    assert len(functions) == len(load_deployment().functions)
    for function in functions.values():
        properties = function["Properties"]

        assert properties["Runtime"] == "python3.13"
        assert properties["Architectures"] == ["arm64"]


def test_handler_points_at_the_flattened_module(template: Template) -> None:
    template.has_resource_properties(
        "AWS::Lambda::Function", {"Handler": "cobro_inmediato.handlers.status.handler"}
    )


def test_function_environment_holds_no_secrets(template: Template) -> None:
    for function in template.find_resources("AWS::Lambda::Function").values():
        variables = function["Properties"]["Environment"]["Variables"]

        assert set(variables) == {
            "POWERTOOLS_SERVICE_NAME",
            "POWERTOOLS_METRICS_NAMESPACE",
            "POWERTOOLS_LOG_LEVEL",
        }


def test_function_roles_can_only_write_their_own_logs(template: Template) -> None:
    for role in template.find_resources("AWS::IAM::Role").values():
        assert "ManagedPolicyArns" not in role["Properties"]

    policies = {
        logical_id: policy
        for logical_id, policy in template.find_resources("AWS::IAM::Policy").items()
        if "BreakGlass" not in logical_id
    }
    assert len(policies) == len(load_deployment().functions)
    for policy in policies.values():
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]:
            assert statement["Effect"] == "Allow"
            assert sorted(statement["Action"]) == ["logs:CreateLogStream", "logs:PutLogEvents"]
            assert statement["Resource"] != "*"


def test_log_groups_expire(template: Template) -> None:
    log_groups = template.find_resources("AWS::Logs::LogGroup")

    assert len(log_groups) == len(load_deployment().functions) + 1
    for log_group in log_groups.values():
        assert log_group["Properties"]["RetentionInDays"] == 30


# --- Alarms and outputs ------------------------------------------------------


def test_every_function_has_an_error_alarm_wired_to_the_topic(template: Template) -> None:
    template.resource_count_is("AWS::SNS::Topic", 1)
    alarms = template.find_resources("AWS::CloudWatch::Alarm")

    assert len(alarms) == len(load_deployment().functions)
    for alarm in alarms.values():
        properties = alarm["Properties"]

        assert properties["MetricName"] == "Errors"
        assert properties["Threshold"] == 1
        assert properties["TreatMissingData"] == "notBreaching"
        assert len(properties["AlarmActions"]) == 1


def test_outputs_expose_what_the_operator_needs(template: Template) -> None:
    outputs = template.to_json()["Outputs"]

    assert {"ApiUrl", "TableName", "AlarmTopicArn", "BreakGlassRoleArn"} <= set(outputs)
