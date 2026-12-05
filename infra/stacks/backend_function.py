"""One backend Lambda function with its own role, log group and error alarm."""

from typing import cast

import jsii
from aws_cdk import AssetHashType, Duration, RemovalPolicy
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cloudwatch_actions
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_sns as sns
from aws_cdk.aws_lambda_python_alpha import BundlingOptions, ICommandHooks, PythonFunction
from constructs import Construct

from stacks.backend_code import BACKEND_DIR, source_hash

# The uv release installed in the bundling image; it must be able to read backend/uv.lock.
UV_VERSION = "0.13.12"

# Left out of the Lambda package: tests, dev tooling and the local adapter.
# Where the functions publish their CloudWatch metrics. A function publishes only when
# it is told the namespace, so this is also what turns its metrics on.
METRICS_NAMESPACE = "CobroInmediato"

ASSET_EXCLUDES = [
    ".venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "__pycache__",
    "*.pyc",
    "local_adapter",
    "scripts",
    "tests",
]


@jsii.implements(ICommandHooks)
class _FlattenSourceLayout:
    """Moves the packages from ``src/`` to the package root, where Lambda imports from.

    ``PythonFunction`` copies ``backend/`` as it is, which would leave the code importable
    only as ``src.cobro_inmediato``. The project files are dropped while at it.
    """

    def before_bundling(self, input_dir: str, output_dir: str) -> list[str]:
        return []

    def after_bundling(self, input_dir: str, output_dir: str) -> list[str]:
        return [
            "cp -R src/. .",
            "rm -rf src pyproject.toml uv.lock requirements.txt",
        ]


class BackendFunction(Construct):
    """A Python 3.13 arm64 function running one handler module of the backend.

    The role starts with permission to write its own logs and nothing else; the stack
    grants each function only what its handler uses.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        module: str,
        alarm_topic: sns.ITopic,
        environment: dict[str, str] | None = None,
        timeout: Duration | None = None,
    ) -> None:
        super().__init__(scope, construct_id)

        self.log_group = logs.LogGroup(
            self,
            "Logs",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )
        self.role = iam.Role(
            self,
            "Role",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
        )
        self.log_group.grant_write(self.role)

        self.function = PythonFunction(
            self,
            "Function",
            entry=str(BACKEND_DIR),
            index=f"src/{module.replace('.', '/')}.py",
            handler="handler",
            runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64,
            memory_size=256,
            timeout=timeout or Duration.seconds(10),
            role=self.role,
            log_group=self.log_group,
            environment={
                "POWERTOOLS_SERVICE_NAME": construct_id,
                "POWERTOOLS_METRICS_NAMESPACE": METRICS_NAMESPACE,
                "POWERTOOLS_LOG_LEVEL": "INFO",
                **(environment or {}),
            },
            bundling=BundlingOptions(
                asset_excludes=ASSET_EXCLUDES,
                asset_hash=source_hash(),
                asset_hash_type=AssetHashType.CUSTOM,
                build_args={"UV_VERSION": UV_VERSION},
                command_hooks=_FlattenSourceLayout(),
            ),
        )
        # PythonFunction derives the handler from the index path ("src.cobro_inmediato...").
        # After the flattening above, the module lives at the package root.
        cast("lambda_.CfnFunction", self.function.node.default_child).handler = f"{module}.handler"

        self.error_alarm = cloudwatch.Alarm(
            self,
            "Errors",
            alarm_description=f"The {construct_id} function failed at least once in 5 minutes.",
            metric=self.function.metric_errors(period=Duration.minutes(5), statistic="Sum"),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        self.error_alarm.add_alarm_action(cloudwatch_actions.SnsAction(alarm_topic))
