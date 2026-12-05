"""The multi-tenant payment backend."""

import json
from collections.abc import Sequence
from typing import Any

import jsii
from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_apigateway as apigateway
from aws_cdk import aws_apigatewayv2 as apigwv2
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cloudwatch_actions
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as events_targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda_event_sources as event_sources
from aws_cdk import aws_logs as logs
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from aws_cdk.aws_apigatewayv2_authorizers import HttpLambdaAuthorizer, HttpLambdaResponseType
from aws_cdk.aws_apigatewayv2_integrations import HttpLambdaIntegration
from constructs import Construct

from stacks.backend_code import DeploymentSpec, load_deployment
from stacks.backend_function import METRICS_NAMESPACE, BackendFunction
from stacks.credentials_key import CredentialsKey

# Functions that need longer than the default: they call Pey, within the Pey client's own
# 15-second budget, and API Gateway gives up at 30. "charges" must outlive its call to Pey
# to record what Pey answered: a POST to Pey is never sent twice. The last three sit behind
# no API: they work through a batch, or through every open charge, one call after another.
FUNCTION_TIMEOUTS = {
    "stores": Duration.seconds(29),
    "charges": Duration.seconds(29),
    "confirmer": Duration.seconds(90),
    "sweeper": Duration.seconds(90),
    "notifier": Duration.seconds(75),
}

# How many batches of a queue are worked on at once. Confirming calls Pey with the store's
# key, and Pey limits calls; notifying calls the stores, which are small WordPress sites.
CONSUMER_CONCURRENCY = {"confirmer": 5, "notifier": 10}
# A message nobody could deal with is kept this long for a person to look at.
DEAD_LETTER_RETENTION = Duration.days(14)

# Where the backend lists its open charges (`charges.py`): the index and its one partition.
OPEN_CHARGES_INDEX = "gsi1"
OPEN_CHARGES_PARTITION = "CHARGE#OPEN"

# What the Pey client publishes about each of its attempts
# (`backend/src/pey_client/metrics.py`, which a test holds these names to).
PEY_METRICS_SERVICE = "pey_client"
PEY_ATTEMPTS_METRIC = "PeyAttempts"
PEY_FAILURES_METRIC = "PeyFailures"
# Pey is failing when more than this share of the attempts of a period got a 5xx or no
# answer, for this many periods in a row. A period with fewer attempts than the floor says
# nothing either way: one request that timed out is not an outage.
PEY_ALARM_PERIOD = Duration.minutes(5)
PEY_ALARM_PERIODS = 2
PEY_ALARM_FAILURE_PERCENT = 50
PEY_ALARM_FEWEST_ATTEMPTS = 5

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

        self._add_queues(deployment)
        self._add_schedules(deployment)
        self._grant_functions(deployment)
        self._add_pey_alarm()
        self._add_outputs()

    def _add_queues(self, deployment: DeploymentSpec) -> None:
        """Each queue feeds one function, a batch at a time.

        The function reports which messages of a batch failed, and those alone come back;
        after `max_receives` tries a message moves to the dead-letter queue, and a message
        there raises an alarm.
        """
        self.queues: dict[str, sqs.Queue] = {}
        self.dead_letter_queues: dict[str, sqs.Queue] = {}
        for name, spec in deployment.queues.items():
            consumer = self.functions[spec.consumer]
            title = name.title().replace("_", "")
            dead_letters = sqs.Queue(
                self,
                f"{title}DeadLetters",
                retention_period=DEAD_LETTER_RETENTION,
                encryption=sqs.QueueEncryption.SQS_MANAGED,
                enforce_ssl=True,
            )
            queue = sqs.Queue(
                self,
                f"{title}Queue",
                # Only when a function dies mid-batch: a failure it reports sets its own
                # delay. AWS asks for six times the consumer's timeout.
                visibility_timeout=Duration.seconds(
                    6 * FUNCTION_TIMEOUTS[spec.consumer].to_seconds()
                ),
                dead_letter_queue=sqs.DeadLetterQueue(
                    queue=dead_letters, max_receive_count=spec.max_receives
                ),
                encryption=sqs.QueueEncryption.SQS_MANAGED,
                enforce_ssl=True,
            )
            # Grants the consumer what polling needs: receive, delete, change visibility.
            consumer.function.add_event_source(
                event_sources.SqsEventSource(
                    queue,
                    batch_size=spec.batch_size,
                    report_batch_item_failures=True,
                    max_concurrency=CONSUMER_CONCURRENCY[spec.consumer],
                )
            )
            consumer.function.add_environment(f"QUEUE_URL_{name.upper()}", queue.queue_url)
            alarm = cloudwatch.Alarm(
                self,
                f"{title}DeadLettersAlarm",
                alarm_description=(
                    f"A message of the {name} queue could not be dealt with and was set aside."
                ),
                metric=dead_letters.metric_approximate_number_of_messages_visible(
                    period=Duration.minutes(1), statistic="Maximum"
                ),
                threshold=0,
                evaluation_periods=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            alarm.add_alarm_action(cloudwatch_actions.SnsAction(self.alarm_topic))
            self.queues[name] = queue
            self.dead_letter_queues[name] = dead_letters

    def _add_schedules(self, deployment: DeploymentSpec) -> None:
        for name, minutes in deployment.schedules.items():
            scheduled = self.functions[name].function
            # A run that fails is not repeated: the next one is a minute away.
            scheduled.configure_async_invoke(retry_attempts=0)
            events.Rule(
                self,
                f"{name.title().replace('_', '')}Schedule",
                description=f"Runs the {name} function every {minutes} minute(s)",
                schedule=events.Schedule.rate(Duration.minutes(minutes)),
                targets=[events_targets.LambdaFunction(scheduled, retry_attempts=0)],
            )

    def _add_pey_alarm(self) -> None:
        """Tell the operator when Pey itself is failing, not one store or one request.

        Every function that calls Pey publishes into the same two series, so the alarm
        needs no list of them. With no attempts there is no data, and that is not an alarm:
        when nobody is buying, nobody can tell whether Pey answers.
        """

        def published(name: str) -> cloudwatch.Metric:
            return cloudwatch.Metric(
                namespace=METRICS_NAMESPACE,
                metric_name=name,
                dimensions_map={"service": PEY_METRICS_SERVICE},
                period=PEY_ALARM_PERIOD,
                statistic="Sum",
            )

        failure_rate = cloudwatch.MathExpression(
            expression=(
                f"IF(attempts >= {PEY_ALARM_FEWEST_ATTEMPTS}, 100 * failures / attempts, 0)"
            ),
            using_metrics={
                "attempts": published(PEY_ATTEMPTS_METRIC),
                "failures": published(PEY_FAILURES_METRIC),
            },
            label="Requests to Pey that failed (%)",
            period=PEY_ALARM_PERIOD,
        )
        self.pey_alarm = cloudwatch.Alarm(
            self,
            "PeyFailuresAlarm",
            alarm_description=(
                "Pey is failing: more than half of the requests to it got a 5xx or no answer "
                "for 10 minutes."
            ),
            metric=failure_rate,
            threshold=PEY_ALARM_FAILURE_PERCENT,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=PEY_ALARM_PERIODS,
            datapoints_to_alarm=PEY_ALARM_PERIODS,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        self.pey_alarm.add_alarm_action(cloudwatch_actions.SnsAction(self.alarm_topic))

    def _grant_functions(self, deployment: DeploymentSpec) -> None:
        """What each function may do: its item families, its credentials, its queues."""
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

        # Receives Pey's webhooks: reads the store, checks the signature with the store's
        # Pey webhook secret, records the delivery and queues the question for the confirmer.
        webhooks = self.functions["pey_webhooks"]
        self._allow_items(webhooks, ["dynamodb:GetItem"], ["STORE#*", "WEBHOOK#*"])
        self._allow_items(webhooks, ["dynamodb:PutItem", "dynamodb:UpdateItem"], ["WEBHOOK#*"])
        self.credentials_key.allow(webhooks, decrypt=["pey_webhook_secret"])
        self._allow_sending(webhooks, "confirmations")

        # The two functions that ask Pey whether a charge was paid, with the store's key:
        # one because a webhook said so, the other because time passed. Both record payments
        # next to the charge, close it, and queue what the store has to hear.
        for name in ("confirmer", "sweeper"):
            asker = self.functions[name]
            self._allow_items(asker, ["dynamodb:GetItem"], ["STORE#*", "CHARGE#*"])
            self._allow_items(
                asker,
                ["dynamodb:ConditionCheckItem", "dynamodb:PutItem", "dynamodb:UpdateItem"],
                ["CHARGE#*"],
            )
            self.credentials_key.allow(asker, decrypt=["pey_api_key"])
            self._allow_sending(asker, "notifications")
        # The sweeper alone lists the open charges, through the index made for it.
        self.functions["sweeper"].role.add_to_policy(
            iam.PolicyStatement(
                actions=["dynamodb:Query"],
                resources=[f"{self.table.table_arn}/index/{OPEN_CHARGES_INDEX}"],
                conditions={
                    "ForAllValues:StringLike": {"dynamodb:LeadingKeys": [OPEN_CHARGES_PARTITION]}
                },
            )
        )

        # Tells a store what happened: reads where the store is and signs with its
        # notify secret. It touches no charge and no Pey credential.
        notifier = self.functions["notifier"]
        self._allow_items(notifier, ["dynamodb:GetItem"], ["STORE#*"])
        self.credentials_key.allow(notifier, decrypt=["notify_secret"])

    def _add_outputs(self) -> None:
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
        for name, dead_letters in self.dead_letter_queues.items():
            CfnOutput(
                self,
                f"{name.title().replace('_', '')}DeadLettersUrl",
                value=dead_letters.queue_url,
                description=f"Where messages of the {name} queue end when nothing could be done",
            )

    def _allow_sending(self, function: BackendFunction, queue_name: str) -> None:
        """Let a function put messages on a queue, and tell it where the queue is."""
        queue = self.queues[queue_name]
        function.role.add_to_policy(
            iam.PolicyStatement(actions=["sqs:SendMessage"], resources=[queue.queue_arn])
        )
        function.function.add_environment(f"QUEUE_URL_{queue_name.upper()}", queue.queue_url)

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
