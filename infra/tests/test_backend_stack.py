"""Template tests for the backend stack: structure and security-relevant properties."""

from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from stacks.backend_code import BACKEND_DIR, load_deployment
from stacks.backend_function import METRICS_NAMESPACE
from stacks.backend_stack import (
    PEY_ATTEMPTS_METRIC,
    PEY_FAILURES_METRIC,
    PEY_METRICS_SERVICE,
    BackendStack,
)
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
        if logical_id.startswith(f"{name.replace('_', '')}Role")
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
        "PeyWebhooksDecrypts",
        "ConfirmerDecrypts",
        "SweeperDecrypts",
        "NotifierDecrypts",
    }
    assert sorted(statements["AccountAdministersTheKey"]["Action"]) == sorted(ADMIN_ACTIONS)


@pytest.mark.parametrize(
    ("function", "statement_id", "purpose"),
    [
        # Checks Pey's signature. It cannot read the key that talks to Pey.
        ("pey_webhooks", "PeyWebhooksDecrypts", "pey_webhook_secret"),
        # Ask Pey with the store's key. They cannot read any signing secret.
        ("confirmer", "ConfirmerDecrypts", "pey_api_key"),
        ("sweeper", "SweeperDecrypts", "pey_api_key"),
        # Signs what a store is told. It cannot read anything of Pey's.
        ("notifier", "NotifierDecrypts", "notify_secret"),
    ],
)
def test_each_function_of_the_confirmation_path_decrypts_one_kind_of_credential(
    template: Template, function: str, statement_id: str, purpose: str
) -> None:
    statement = key_statements(template)[statement_id]

    assert statement["Action"] == "kms:Decrypt"
    assert statement["Principal"] == {
        "AWS": {"Fn::GetAtt": [function_role(template, function), "Arn"]}
    }
    assert statement["Condition"]["StringEquals"] == {"kms:EncryptionContext:purpose": [purpose]}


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
    # The only doors without a guard: the liveness check, the redemption of a code, and
    # Pey's webhooks, whose signature only the function behind can check (it needs the body).
    assert sorted(key for key, route in routes.items() if route["AuthorizationType"] == "NONE") == [
        "GET /v1/health",
        "POST /v1/pey/webhooks/{store_id}",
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


def schedules(template: Template) -> dict[str, Any]:
    """The EventBridge rules that run on a clock. The others react to events."""
    return {
        logical_id: rule
        for logical_id, rule in template.find_resources("AWS::Events::Rule").items()
        if "ScheduleExpression" in rule["Properties"]
    }


def test_only_api_gateway_and_the_schedule_may_invoke_the_functions(template: Template) -> None:
    permissions = template.find_resources("AWS::Lambda::Permission")
    [rule] = schedules(template)

    assert permissions
    by_principal: dict[str, list[dict[str, Any]]] = {}
    for permission in permissions.values():
        properties = permission["Properties"]
        assert properties["Action"] == "lambda:InvokeFunction"
        assert "SourceArn" in properties
        by_principal.setdefault(properties["Principal"], []).append(properties)

    assert set(by_principal) == {"apigateway.amazonaws.com", "events.amazonaws.com"}
    # The schedule, and only it, may run the sweeper, and nothing else.
    [scheduled] = by_principal["events.amazonaws.com"]
    assert scheduled["SourceArn"] == {"Fn::GetAtt": [rule, "Arn"]}
    assert scheduled["FunctionName"]["Fn::GetAtt"][0].startswith("sweeper")
    for permission in by_principal["apigateway.amazonaws.com"]:
        assert not permission["FunctionName"]["Fn::GetAtt"][0].startswith(
            ("sweeper", "confirmer", "notifier")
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
    data = powertools | {"TABLE_NAME", "CREDENTIALS_KEY_ID"}
    expected = {
        "status": powertools,
        "authorizer": data,
        "stores": data,
        "charges": data,
        "pey_webhooks": data | {"QUEUE_URL_CONFIRMATIONS"},
        "confirmer": data | {"QUEUE_URL_CONFIRMATIONS", "QUEUE_URL_NOTIFICATIONS"},
        "sweeper": data | {"QUEUE_URL_NOTIFICATIONS"},
        "notifier": data | {"QUEUE_URL_NOTIFICATIONS"},
    }
    queue_urls = {
        f"QUEUE_URL_{name.upper()}": stack.resolve(queue.queue_url)
        for name, queue in stack.queues.items()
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
        for variable, url in queue_urls.items():
            assert variables.get(variable, url) == url
        # In AWS the backend talks to the real Pey and stores are on https.
        assert "PEY_MODE" not in variables
        assert "ALLOW_HTTP_STORE_URLS" not in variables


def role_statements(template: Template, name: str) -> list[tuple[list[str], dict[str, Any]]]:
    """Every statement of a function's role, as its actions and the statement itself."""
    role = function_role(template, name)
    found: list[tuple[list[str], dict[str, Any]]] = []
    for policy in template.find_resources("AWS::IAM::Policy").values():
        if policy["Properties"]["Roles"] != [{"Ref": role}]:
            continue
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]:
            actions = statement["Action"]
            found.append(([actions] if isinstance(actions, str) else actions, statement))
    return found


def table_permissions(template: Template, name: str) -> dict[str, list[str]]:
    """Action -> the partition-key patterns a function may use it on."""
    granted: dict[str, list[str]] = {}
    for actions, statement in role_statements(template, name):
        if actions[0].startswith("logs:"):
            assert sorted(actions) == ["logs:CreateLogStream", "logs:PutLogEvents"]
            assert statement["Resource"] != "*"
            continue
        if actions[0].startswith("sqs:"):
            # `queue_permissions` reads these.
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


def test_the_webhook_receiver_records_deliveries_and_touches_no_charge(
    template: Template,
) -> None:
    assert table_permissions(template, "pey_webhooks") == {
        "dynamodb:GetItem": ["STORE#*", "WEBHOOK#*"],
        "dynamodb:PutItem": ["WEBHOOK#*"],
        "dynamodb:UpdateItem": ["WEBHOOK#*"],
    }


def test_the_confirmer_and_the_sweeper_close_charges_and_only_read_stores(
    template: Template,
) -> None:
    closing = {
        "dynamodb:GetItem": ["STORE#*", "CHARGE#*"],
        "dynamodb:ConditionCheckItem": ["CHARGE#*"],
        "dynamodb:PutItem": ["CHARGE#*"],
        "dynamodb:UpdateItem": ["CHARGE#*"],
    }

    assert table_permissions(template, "confirmer") == closing
    assert table_permissions(template, "sweeper") == {
        **closing,
        "dynamodb:Query": ["CHARGE#OPEN"],
    }


def test_the_notifier_reads_stores_and_writes_nothing(template: Template) -> None:
    assert table_permissions(template, "notifier") == {"dynamodb:GetItem": ["STORE#*"]}


def test_only_the_sweeper_queries_and_only_the_index_of_open_charges(template: Template) -> None:
    queries = [
        (name, statement)
        for name in load_deployment().functions
        for actions, statement in role_statements(template, name)
        if "dynamodb:Query" in actions
    ]

    [(name, statement)] = queries
    assert name == "sweeper"
    assert statement["Action"] == "dynamodb:Query"
    assert statement["Resource"]["Fn::Join"][1][-1] == "/index/gsi1"
    assert statement["Condition"] == {
        "ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["CHARGE#OPEN"]}
    }


# --- Queues ------------------------------------------------------------------

CONSUME = sorted(
    [
        "sqs:ReceiveMessage",
        "sqs:ChangeMessageVisibility",
        "sqs:GetQueueUrl",
        "sqs:DeleteMessage",
        "sqs:GetQueueAttributes",
    ]
)


def queue_id(template: Template, prefix: str) -> str:
    """The logical id of a queue, by the start of its name."""
    [logical_id] = [
        logical_id
        for logical_id in template.find_resources("AWS::SQS::Queue")
        if logical_id.startswith(prefix)
    ]
    return logical_id


def queue_permissions(template: Template, name: str) -> dict[str, list[str]]:
    """Queue (by the start of its logical id) -> the SQS actions a function has on it."""
    granted: dict[str, list[str]] = {}
    for actions, statement in role_statements(template, name):
        if not actions[0].startswith("sqs:"):
            continue
        assert statement["Effect"] == "Allow"
        assert "Condition" not in statement
        [resource, attribute] = statement["Resource"]["Fn::GetAtt"]
        assert attribute == "Arn"
        queue = "Confirmations" if resource.startswith("Confirmations") else "Notifications"
        assert resource.startswith(f"{queue}Queue"), "nobody is granted a dead-letter queue"
        granted.setdefault(queue, []).extend(actions)
    return {queue: sorted(actions) for queue, actions in granted.items()}


def test_each_function_reaches_only_its_own_queue_in_its_own_direction(
    template: Template,
) -> None:
    assert queue_permissions(template, "pey_webhooks") == {"Confirmations": ["sqs:SendMessage"]}
    assert queue_permissions(template, "confirmer") == {
        "Confirmations": CONSUME,
        "Notifications": ["sqs:SendMessage"],
    }
    assert queue_permissions(template, "sweeper") == {"Notifications": ["sqs:SendMessage"]}
    assert queue_permissions(template, "notifier") == {"Notifications": CONSUME}
    for name in ("status", "authorizer", "stores", "charges"):
        assert queue_permissions(template, name) == {}


def test_each_queue_has_a_dead_letter_queue_and_is_encrypted(template: Template) -> None:
    deployment = load_deployment()
    queues = template.find_resources("AWS::SQS::Queue")

    assert len(queues) == 2 * len(deployment.queues)
    for queue in queues.values():
        assert queue["Properties"]["SqsManagedSseEnabled"] is True
    expected_visibility = {"confirmations": 6 * 90, "notifications": 6 * 75}
    for name, spec in deployment.queues.items():
        title = name.title()
        properties = queues[queue_id(template, f"{title}Queue")]["Properties"]
        dead = queue_id(template, f"{title}DeadLetters")

        assert properties["RedrivePolicy"] == {
            "deadLetterTargetArn": {"Fn::GetAtt": [dead, "Arn"]},
            "maxReceiveCount": spec.max_receives,
        }
        assert properties["VisibilityTimeout"] == expected_visibility[name]
        assert queues[dead]["Properties"]["MessageRetentionPeriod"] == 14 * 24 * 3600
        assert "RedrivePolicy" not in queues[dead]["Properties"]


def test_every_queue_refuses_plain_http(template: Template) -> None:
    policies = template.find_resources("AWS::SQS::QueuePolicy")

    guarded = set()
    for policy in policies.values():
        [statement] = policy["Properties"]["PolicyDocument"]["Statement"]
        assert statement["Effect"] == "Deny"
        assert statement["Action"] == "sqs:*"
        assert statement["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
        guarded |= {queue["Ref"] for queue in policy["Properties"]["Queues"]}
    assert guarded == set(template.find_resources("AWS::SQS::Queue"))


def test_each_queue_feeds_its_consumer_in_batches_that_can_fail_in_part(
    template: Template,
) -> None:
    deployment = load_deployment()
    mappings = template.find_resources("AWS::Lambda::EventSourceMapping")

    assert len(mappings) == len(deployment.queues)
    concurrency = {"confirmations": 5, "notifications": 10}
    for name, spec in deployment.queues.items():
        queue = queue_id(template, f"{name.title()}Queue")
        [mapping] = [
            mapping["Properties"]
            for mapping in mappings.values()
            if mapping["Properties"]["EventSourceArn"] == {"Fn::GetAtt": [queue, "Arn"]}
        ]

        assert mapping["FunctionName"]["Ref"].startswith(spec.consumer)
        assert mapping["BatchSize"] == spec.batch_size
        assert mapping["FunctionResponseTypes"] == ["ReportBatchItemFailures"]
        assert mapping["ScalingConfig"] == {"MaximumConcurrency": concurrency[name]}


def test_a_message_in_a_dead_letter_queue_raises_an_alarm(template: Template) -> None:
    alarms = [
        alarm["Properties"]
        for alarm in template.find_resources("AWS::CloudWatch::Alarm").values()
        if alarm["Properties"].get("Namespace") == "AWS/SQS"
    ]

    watched = set()
    for alarm in alarms:
        assert alarm["MetricName"] == "ApproximateNumberOfMessagesVisible"
        assert (alarm["Threshold"], alarm["ComparisonOperator"]) == (0, "GreaterThanThreshold")
        assert (alarm["Period"], alarm["EvaluationPeriods"]) == (60, 1)
        assert alarm["TreatMissingData"] == "notBreaching"
        assert len(alarm["AlarmActions"]) == 1
        [dimension] = alarm["Dimensions"]
        watched.add(dimension["Value"]["Fn::GetAtt"][0])
    assert watched == {
        queue_id(template, "ConfirmationsDeadLetters"),
        queue_id(template, "NotificationsDeadLetters"),
    }


# --- Schedule ----------------------------------------------------------------


def test_the_sweeper_runs_every_minute_and_a_failed_run_is_not_repeated(
    template: Template,
) -> None:
    [rule] = schedules(template).values()
    [target] = rule["Properties"]["Targets"]

    assert rule["Properties"]["ScheduleExpression"] == "rate(1 minute)"
    assert rule["Properties"]["State"] == "ENABLED"
    assert target["Arn"]["Fn::GetAtt"][0].startswith("sweeper")
    assert target["RetryPolicy"] == {"MaximumRetryAttempts": 0}
    [config] = template.find_resources("AWS::Lambda::EventInvokeConfig").values()
    assert config["Properties"]["FunctionName"]["Ref"].startswith("sweeper")
    assert config["Properties"]["MaximumRetryAttempts"] == 0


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
            assert not {"dynamodb:Scan", "dynamodb:BatchGetItem"} & set(actions)


def test_the_stores_function_has_time_to_ask_pey(template: Template) -> None:
    timeouts = {
        function["Properties"]["Environment"]["Variables"]["POWERTOOLS_SERVICE_NAME"]: function[
            "Properties"
        ]["Timeout"]
        for function in template.find_resources("AWS::Lambda::Function").values()
    }

    # Behind the API: under API Gateway's 30 seconds, over the Pey client's 15. The last
    # three work through a batch or a list, one call to Pey or to a store after another.
    assert timeouts == {
        "status": 10,
        "authorizer": 10,
        "stores": 29,
        "charges": 29,
        "pey_webhooks": 10,
        "confirmer": 90,
        "sweeper": 90,
        "notifier": 75,
    }


def test_log_groups_expire(template: Template) -> None:
    log_groups = template.find_resources("AWS::Logs::LogGroup")

    assert len(log_groups) == len(load_deployment().functions) + 1
    for log_group in log_groups.values():
        assert log_group["Properties"]["RetentionInDays"] == 30


# --- Alarms and outputs ------------------------------------------------------


def test_every_function_has_an_error_alarm_wired_to_the_topic(template: Template) -> None:
    template.resource_count_is("AWS::SNS::Topic", 1)
    alarms = {
        logical_id: alarm
        for logical_id, alarm in template.find_resources("AWS::CloudWatch::Alarm").items()
        if alarm["Properties"].get("Namespace") == "AWS/Lambda"
    }

    assert len(alarms) == len(load_deployment().functions)
    for alarm in alarms.values():
        properties = alarm["Properties"]

        assert properties["MetricName"] == "Errors"
        assert properties["Threshold"] == 1
        assert properties["TreatMissingData"] == "notBreaching"
        assert len(properties["AlarmActions"]) == 1


def test_pey_failing_raises_an_alarm(template: Template) -> None:
    [properties] = [
        alarm["Properties"]
        for alarm in template.find_resources("AWS::CloudWatch::Alarm").values()
        if "Metrics" in alarm["Properties"]
    ]
    queries = {query["Id"]: query for query in properties["Metrics"]}
    [rate] = [query for query in queries.values() if "Expression" in query]

    # More than half of at least five attempts, two five-minute periods in a row.
    assert rate["Expression"] == "IF(attempts >= 5, 100 * failures / attempts, 0)"
    assert rate.get("ReturnData", True) is True
    assert (properties["Threshold"], properties["ComparisonOperator"]) == (
        50,
        "GreaterThanThreshold",
    )
    assert (properties["EvaluationPeriods"], properties["DatapointsToAlarm"]) == (2, 2)
    # Nobody buying is not Pey failing.
    assert properties["TreatMissingData"] == "notBreaching"
    assert len(properties["AlarmActions"]) == 1
    for name, metric in (("attempts", "PeyAttempts"), ("failures", "PeyFailures")):
        stat = queries[name]["MetricStat"]
        assert queries[name]["ReturnData"] is False
        assert (stat["Period"], stat["Stat"]) == (300, "Sum")
        assert stat["Metric"] == {
            "Namespace": "CobroInmediato",
            "MetricName": metric,
            # One series for every function: the client names itself, not its function.
            "Dimensions": [{"Name": "service", "Value": "pey_client"}],
        }


def test_the_alarm_reads_the_metrics_the_pey_client_publishes(template: Template) -> None:
    client = (BACKEND_DIR / "src" / "pey_client" / "metrics.py").read_text(encoding="utf-8")

    for constant, value in (
        ("SERVICE", PEY_METRICS_SERVICE),
        ("ATTEMPTS", PEY_ATTEMPTS_METRIC),
        ("FAILURES", PEY_FAILURES_METRIC),
    ):
        assert f'\n{constant} = "{value}"\n' in client
    # The client publishes where it is told a namespace, and the alarm reads that one.
    assert 'NAMESPACE_VARIABLE = "POWERTOOLS_METRICS_NAMESPACE"' in client
    for function in template.find_resources("AWS::Lambda::Function").values():
        variables = function["Properties"]["Environment"]["Variables"]
        if "POWERTOOLS_SERVICE_NAME" in variables:
            assert variables["POWERTOOLS_METRICS_NAMESPACE"] == METRICS_NAMESPACE


def test_there_are_no_alarms_but_the_ones_described(template: Template) -> None:
    # One for each function, one for each dead-letter queue, one for Pey.
    deployment = load_deployment()

    template.resource_count_is(
        "AWS::CloudWatch::Alarm", len(deployment.functions) + len(deployment.queues) + 1
    )


def test_outputs_expose_what_the_operator_needs(template: Template) -> None:
    outputs = template.to_json()["Outputs"]

    assert set(outputs) == {
        "ApiUrl",
        "TableName",
        "AlarmTopicArn",
        "BreakGlassRoleArn",
        "ConfirmationsDeadLettersUrl",
        "NotificationsDeadLettersUrl",
    }
