"""The multi-tenant payment backend."""

import json
from collections.abc import Sequence
from typing import Any

import jsii
from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_apigateway as apigateway
from aws_cdk import aws_apigatewayv2 as apigwv2
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk import aws_sns as sns
from aws_cdk.aws_apigatewayv2_authorizers import HttpLambdaAuthorizer, HttpLambdaResponseType
from aws_cdk.aws_apigatewayv2_integrations import HttpLambdaIntegration
from constructs import Construct

from stacks.backend_code import load_deployment
from stacks.backend_function import BackendFunction
from stacks.credentials_key import CredentialsKey

# Functions that need longer than the default: they call Pey, within the Pey client's own
# 15-second budget, and API Gateway gives up at 30. "charges" must outlive its call to Pey
# to record what Pey answered: a POST to Pey is never sent twice.
FUNCTION_TIMEOUTS = {"stores": Duration.seconds(29), "charges": Duration.seconds(29)}

# Requests per second allowed across the whole API, and the burst above it.
THROTTLE_RATE_LIMIT = 50
THROTTLE_BURST_LIMIT = 100

# One JSON line per request. No headers, query strings or bodies: those can carry secrets.
ACCESS_LOG_FORMAT = {
    "requestId": "$context.requestId",
    "time": "$context.requestTime",
    "sourceIp": "$context.identity.sourceIp",
    "method": "$context.httpMethod",
    "routeKey": "$context.routeKey",
    "status": "$context.status",
    "responseLength": "$context.responseLength",
    "responseLatency": "$context.responseLatency",
    "integrationError": "$context.integrationErrorMessage",
}


@jsii.implements(apigwv2.IAccessLogSettings)
class _AccessLogs:
    def __init__(self, log_group: logs.ILogGroup) -> None:
        self._destination = apigwv2.LogGroupLogDestination(log_group)

    @property
    def destination(self) -> apigwv2.IAccessLogDestination:
        return self._destination

    @property
    def format(self) -> apigateway.AccessLogFormat | None:
        return apigateway.AccessLogFormat.custom(json.dumps(ACCESS_LOG_FORMAT))


class BackendStack(Stack):
    """HTTP API, Python Lambdas and DynamoDB table that sit between stores and Pey.

    Deliberately environment-agnostic (no account or region in code) so the operator can
    deploy it into any AWS account with a single ``cdk deploy``.

    ``retain_data`` keeps the table and the encryption key when the stack is deleted, and
    protects the table from deletion. Turn it off only for throwaway deployments.

    ``break_glass_principals`` are the ARNs of the IAM users or roles that may assume the
    role that decrypts store credentials by hand. By default IAM decides.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        retain_data: bool = True,
        break_glass_principals: Sequence[str] = (),
        **kwargs: Any,
    ) -> None:
        super().__init__(
            scope,
            construct_id,
            description="Cobro Inmediato for WooCommerce: payment backend",
            **kwargs,
        )
        deployment = load_deployment()
        data_removal = RemovalPolicy.RETAIN if retain_data else RemovalPolicy.DESTROY

        # --- Data ------------------------------------------------------------

        def key(name: str) -> dynamodb.Attribute:
            return dynamodb.Attribute(name=name, type=dynamodb.AttributeType.STRING)

        self.table = dynamodb.TableV2(
            self,
            "Table",
            partition_key=key(deployment.table.partition_key),
            sort_key=key(deployment.table.sort_key),
            billing=dynamodb.Billing.on_demand(),
            time_to_live_attribute=deployment.table.ttl_attribute,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            global_secondary_indexes=[
                dynamodb.GlobalSecondaryIndexPropsV2(
                    index_name=index.name,
                    partition_key=key(index.partition_key),
                    sort_key=key(index.sort_key),
                    projection_type=dynamodb.ProjectionType.KEYS_ONLY,
                )
                for index in deployment.table.indexes
            ],
            deletion_protection=retain_data,
            removal_policy=data_removal,
        )

        # --- Operations ------------------------------------------------------

        # Every alarm of this stack notifies this topic; the operator subscribes to it.
        self.alarm_topic = sns.Topic(
            self,
            "AlarmTopic",
            display_name="Cobro Inmediato alarms",
            enforce_ssl=True,
        )

        # --- Credentials ----------------------------------------------------

        # Encrypts each store's Pey API key and webhook secret. No function can use it until
        # it is named with `self.credentials_key.allow(...)`, next to its other grants.
        self.credentials_key = CredentialsKey(
            self,
            "StoreCredentialsKey",
            purposes=deployment.credential_purposes,
            alias=f"alias/{construct_id}/store-credentials",
            removal_policy=data_removal,
            alarm_topic=self.alarm_topic,
            break_glass_principals=break_glass_principals,
        )
        # A person who breaks glass needs the ciphertext too: the items of the stores, which
        # hold nothing readable without the key.
        self.credentials_key.break_glass_role.add_to_policy(
            iam.PolicyStatement(
                sid="ReadStoreItems",
                actions=["dynamodb:GetItem"],
                resources=[self.table.table_arn],
                conditions={"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["STORE#*"]}},
            )
        )

        # --- HTTP API --------------------------------------------------------

        self.api = apigwv2.HttpApi(
            self,
            "Api",
            api_name=construct_id,
            description="Cobro Inmediato: stores and Pey webhooks talk to the backend here",
            create_default_stage=False,
        )
        access_logs = logs.LogGroup(
            self,
            "ApiAccessLogs",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )
        apigwv2.HttpStage(
            self,
            "DefaultStage",
            http_api=self.api,
            stage_name="$default",
            auto_deploy=True,
            throttle=apigwv2.ThrottleSettings(
                rate_limit=THROTTLE_RATE_LIMIT, burst_limit=THROTTLE_BURST_LIMIT
            ),
            access_log_settings=_AccessLogs(access_logs),
        )

        self.functions = {
            name: BackendFunction(
                self,
                name,
                module=module,
                alarm_topic=self.alarm_topic,
                timeout=FUNCTION_TIMEOUTS.get(name),
            )
            for name, module in deployment.functions.items()
        }
        # A request is checked anew every time: its signature and its id are good once.
        authorizers = {
            name: HttpLambdaAuthorizer(
                f"{name}Authorizer",
                self.functions[spec.function].function,
                authorizer_name=name,
                response_types=[HttpLambdaResponseType.SIMPLE],
                results_cache_ttl=Duration.seconds(0),
                identity_source=[f"$request.header.{header}" for header in spec.identity_headers],
            )
            for name, spec in deployment.authorizers.items()
        }
        integrations = {
            name: HttpLambdaIntegration(f"{name}Integration", self.functions[name].function)
            for name in sorted({route.function for route in deployment.routes})
        }
        for route in deployment.routes:
            self.api.add_routes(
                path=route.path,
                methods=[apigwv2.HttpMethod[route.method]],
                integration=integrations[route.function],
                authorizer=authorizers.get(route.auth),
            )

        # --- What each function may do ---------------------------------------

        # The authorizer reads a store and its signing secret, and records request ids.
        authorizer = self.functions["authorizer"]
        self._allow_items(authorizer, ["dynamodb:GetItem"], ["STORE#*"])
        self._allow_items(authorizer, ["dynamodb:PutItem"], ["NONCE#*"])
        self.credentials_key.allow(authorizer, decrypt=["store_secret"])

        # Connecting a store redeems an onboarding code and writes the store with its four
        # credentials. It encrypts all of them and can decrypt none.
        stores = self.functions["stores"]
        self._allow_items(stores, ["dynamodb:GetItem"], ["STORE#*", "ONBOARDING#*"])
        self._allow_items(stores, ["dynamodb:DeleteItem"], ["ONBOARDING#*"])
        self._allow_items(
            stores,
            ["dynamodb:ConditionCheckItem", "dynamodb:PutItem", "dynamodb:UpdateItem"],
            ["STORE#*"],
        )
        self.credentials_key.allow(stores, encrypt=deployment.credential_purposes)

        # Creates charges: claims the order, calls Pey with the store's key, records the
        # outcome. It reads the store for its key and its URL and changes nothing of it.
        charges = self.functions["charges"]
        self._allow_items(charges, ["dynamodb:GetItem"], ["STORE#*", "ORDER#*", "CHARGE#*"])
        self._allow_items(charges, ["dynamodb:PutItem"], ["ORDER#*", "CHARGE#*"])
        self._allow_items(charges, ["dynamodb:UpdateItem"], ["CHARGE#*"])
        self.credentials_key.allow(charges, decrypt=["pey_api_key"])

        # --- Outputs ---------------------------------------------------------

        CfnOutput(
            self,
            "ApiUrl",
            value=self.api.api_endpoint,
            description="Backend URL to enter in the plugin settings",
        )
        CfnOutput(
            self,
            "TableName",
            value=self.table.table_name,
            description="DynamoDB table holding stores and charges",
        )
        CfnOutput(
            self,
            "BreakGlassRoleArn",
            value=self.credentials_key.break_glass_role.role_arn,
            description="Role to assume to decrypt a store credential by hand (it notifies)",
        )
        CfnOutput(
            self,
            "AlarmTopicArn",
            value=self.alarm_topic.topic_arn,
            description="Subscribe to this SNS topic to be notified of alarms",
        )

    def _allow_items(
        self, function: BackendFunction, actions: list[str], partitions: list[str]
    ) -> None:
        """Let a function use the table, for items whose partition key matches a pattern.

        Item families share the table and differ by the prefix of their partition key, so
        the prefix is how a function is kept to the families it handles.
        """
        function.role.add_to_policy(
            iam.PolicyStatement(
                actions=actions,
                resources=[self.table.table_arn],
                conditions={"ForAllValues:StringLike": {"dynamodb:LeadingKeys": partitions}},
            )
        )
        function.function.add_environment("TABLE_NAME", self.table.table_name)
