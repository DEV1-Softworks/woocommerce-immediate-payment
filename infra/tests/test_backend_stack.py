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


def key_statements(template: Template) -> dict[str, dict[str, Any]]:
    keys = template.find_resources("AWS::KMS::Key")
    statements = next(iter(keys.values()))["Properties"]["KeyPolicy"]["Statement"]
    return {statement["Sid"]: statement for statement in statements}


def function_role(template: Template, name: str) -> str:
    """The logical id of the role of one function."""
    [logical_id] = [
        logical_id
        for logical_id in template.find_resources("AWS::IAM::Role")
        if logical_id.startswith(f"{name}Role")
    ]
    return logical_id


def test_the_key_policy_names_exactly_the_functions_that_need_the_key(template: Template) -> None:
    """``test_credentials_key.py`` covers the shape of a statement; this is who gets which."""
    statements = key_statements(template)

    assert set(statements) == {
        "AccountAdministersTheKey",
        "BreakGlassDecrypts",
        "AuthorizerDecrypts",
        "StoresEncrypts",
        "ChargesDecrypts",
    }
    assert sorted(statements["AccountAdministersTheKey"]["Action"]) == sorted(ADMIN_ACTIONS)


def test_the_authorizer_decrypts_the_store_secret_and_nothing_else(template: Template) -> None:
    statement = key_statements(template)["AuthorizerDecrypts"]

    assert statement["Action"] == "kms:Decrypt"
    assert statement["Principal"] == {
        "AWS": {"Fn::GetAtt": [function_role(template, "authorizer"), "Arn"]}
    }
    assert statement["Condition"]["StringEquals"] == {
        "kms:EncryptionContext:purpose": ["store_secret"]
    }


def test_the_charges_function_decrypts_the_pey_api_key_and_nothing_else(
    template: Template,
) -> None:
    statement = key_statements(template)["ChargesDecrypts"]

    assert statement["Action"] == "kms:Decrypt"
    assert statement["Principal"] == {
        "AWS": {"Fn::GetAtt": [function_role(template, "charges"), "Arn"]}
    }
    assert statement["Condition"]["StringEquals"] == {
        "kms:EncryptionContext:purpose": ["pey_api_key"]
    }


def test_the_stores_function_encrypts_every_credential_and_decrypts_none(
    template: Template,
) -> None:
    statement = key_statements(template)["StoresEncrypts"]

    assert statement["Action"] == "kms:Encrypt"
    assert statement["Principal"] == {
        "AWS": {"Fn::GetAtt": [function_role(template, "stores"), "Arn"]}
    }
    assert statement["Condition"]["StringEquals"] == {
        "kms:EncryptionContext:purpose": sorted(load_deployment().credential_purposes)
    }


def test_no_role_carries_a_kms_statement(template: Template) -> None:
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


def test_routes_are_public_or_guarded_exactly_as_described(template: Template) -> None:
    [authorizer_id] = template.find_resources("AWS::ApiGatewayV2::Authorizer")
    routes = {
        route["Properties"]["RouteKey"]: route["Properties"]
        for route in template.find_resources("AWS::ApiGatewayV2::Route").values()
    }

    for described in load_deployment().routes:
        route = routes[f"{described.method} {described.path}"]
        if described.auth == "none":
            assert route["AuthorizationType"] == "NONE", described.path
            assert "AuthorizerId" not in route
        else:
            assert route["AuthorizationType"] == "CUSTOM", described.path
            assert route["AuthorizerId"] == {"Ref": authorizer_id}
    # The only doors without a guard: the liveness check and the redemption of a code.
    assert sorted(key for key, route in routes.items() if route["AuthorizationType"] == "NONE") == [
        "GET /v1/health",
        "POST /v1/stores/connect",
    ]


def test_the_authorizer_sees_every_request_and_needs_all_five_headers(template: Template) -> None:
    spec = load_deployment().authorizers["store"]

    template.resource_count_is("AWS::ApiGatewayV2::Authorizer", 1)
    template.has_resource_properties(
        "AWS::ApiGatewayV2::Authorizer",
        {
            "AuthorizerType": "REQUEST",
            "AuthorizerPayloadFormatVersion": "2.0",
            "EnableSimpleResponses": True,
            # No cache: a signature and its request id are good for one request.
            "AuthorizerResultTtlInSeconds": 0,
            "IdentitySource": [f"$request.header.{header}" for header in spec.identity_headers],
        },
    )
    assert len(spec.identity_headers) == 5


def test_only_api_gateway_may_invoke_the_functions(template: Template) -> None:
    permissions = template.find_resources("AWS::Lambda::Permission")

    assert permissions
    for permission in permissions.values():
        assert permission["Properties"]["Principal"] == "apigateway.amazonaws.com"
        assert permission["Properties"]["Action"] == "lambda:InvokeFunction"
        assert "SourceArn" in permission["Properties"]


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
    handlers = sorted(
        function["Properties"]["Handler"]
        for function in template.find_resources("AWS::Lambda::Function").values()
    )

    assert handlers == sorted(
        f"{module}.handler" for module in load_deployment().functions.values()
    )


def test_function_environment_holds_names_of_resources_and_no_secrets(
    stack: BackendStack, template: Template
) -> None:
    powertools = {
        "POWERTOOLS_SERVICE_NAME",
        "POWERTOOLS_METRICS_NAMESPACE",
        "POWERTOOLS_LOG_LEVEL",
    }
    expected = {
        "status": powertools,
        "authorizer": powertools | {"TABLE_NAME", "CREDENTIALS_KEY_ID"},
        "stores": powertools | {"TABLE_NAME", "CREDENTIALS_KEY_ID"},
        "charges": powertools | {"TABLE_NAME", "CREDENTIALS_KEY_ID"},
    }
    table_name = stack.resolve(stack.table.table_name)
    key_arn = stack.resolve(stack.credentials_key.key.key_arn)

    functions = template.find_resources("AWS::Lambda::Function")
    assert len(functions) == len(expected)
    for function in functions.values():
        variables = function["Properties"]["Environment"]["Variables"]
        name = variables["POWERTOOLS_SERVICE_NAME"]

        assert set(variables) == expected[name], name
        assert variables.get("TABLE_NAME", table_name) == table_name
        assert variables.get("CREDENTIALS_KEY_ID", key_arn) == key_arn
        # In AWS the backend talks to the real Pey and stores are on https.
        assert "PEY_MODE" not in variables
        assert "ALLOW_HTTP_STORE_URLS" not in variables


def table_permissions(template: Template, name: str) -> dict[str, list[str]]:
    """Action -> the partition-key patterns a function may use it on."""
    role = function_role(template, name)
    granted: dict[str, list[str]] = {}
    for policy in template.find_resources("AWS::IAM::Policy").values():
        if policy["Properties"]["Roles"] != [{"Ref": role}]:
            continue
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]:
            actions = statement["Action"]
            actions = [actions] if isinstance(actions, str) else actions
            if actions[0].startswith("logs:"):
                assert sorted(actions) == ["logs:CreateLogStream", "logs:PutLogEvents"]
                assert statement["Resource"] != "*"
                continue
            assert statement["Effect"] == "Allow"
            assert statement["Resource"] != "*"
            assert list(statement["Condition"]) == ["ForAllValues:StringLike"]
            patterns = statement["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"]
            for action in actions:
                granted.setdefault(action, []).extend(patterns)
    return granted


def test_each_function_reaches_only_its_own_item_families(template: Template) -> None:
    assert table_permissions(template, "status") == {}
    assert table_permissions(template, "authorizer") == {
        "dynamodb:GetItem": ["STORE#*"],
        "dynamodb:PutItem": ["NONCE#*"],
    }
    assert table_permissions(template, "stores") == {
        "dynamodb:GetItem": ["STORE#*", "ONBOARDING#*"],
        "dynamodb:DeleteItem": ["ONBOARDING#*"],
        "dynamodb:ConditionCheckItem": ["STORE#*"],
        "dynamodb:PutItem": ["STORE#*"],
        "dynamodb:UpdateItem": ["STORE#*"],
    }


def test_the_charges_function_writes_orders_and_charges_and_only_reads_stores(
    template: Template,
) -> None:
    assert table_permissions(template, "charges") == {
        "dynamodb:GetItem": ["STORE#*", "ORDER#*", "CHARGE#*"],
        "dynamodb:PutItem": ["ORDER#*", "CHARGE#*"],
        "dynamodb:UpdateItem": ["CHARGE#*"],
    }


def test_no_role_has_a_managed_policy_a_wildcard_resource_or_a_scan(template: Template) -> None:
    for role in template.find_resources("AWS::IAM::Role").values():
        assert "ManagedPolicyArns" not in role["Properties"]

    for policy in template.find_resources("AWS::IAM::Policy").values():
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]:
            actions = statement["Action"]
            actions = [actions] if isinstance(actions, str) else actions

            assert statement["Effect"] == "Allow"
            assert statement["Resource"] != "*"
            assert not any("*" in action for action in actions)
            assert not {"dynamodb:Scan", "dynamodb:Query", "dynamodb:BatchGetItem"} & set(actions)


def test_the_stores_function_has_time_to_ask_pey(template: Template) -> None:
    timeouts = {
        function["Properties"]["Environment"]["Variables"]["POWERTOOLS_SERVICE_NAME"]: function[
            "Properties"
        ]["Timeout"]
        for function in template.find_resources("AWS::Lambda::Function").values()
    }

    # Under API Gateway's 30 seconds, over the Pey client's 15.
    assert timeouts == {"status": 10, "authorizer": 10, "stores": 29, "charges": 29}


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
