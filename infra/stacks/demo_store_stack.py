"""The demo store: a WooCommerce site with the plugin, on one EC2 instance behind CloudFront.

It is a store like any merchant's and knows nothing about the backend stack: an
administrator connects it from the plugin's page, with an onboarding code and their own
Pey credentials, which never pass through CDK.
"""

import hashlib
from pathlib import Path
from typing import Any

from aws_cdk import (
    Aws,
    CfnCondition,
    CfnOutput,
    Duration,
    Fn,
    IgnoreMode,
    RemovalPolicy,
    Stack,
    custom_resources,
)
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3_assets as s3_assets
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_ssm as ssm
from constructs import Construct

REPO_DIR = Path(__file__).resolve().parents[2]
PLUGIN_DIR = REPO_DIR / "plugin" / "cobro-inmediato"
# What the instance runs: the Compose file, the provisioning script (`infra/demo_store/`)
# and the files the local store uses too (`docker/wordpress/`).
STORE_FILES_DIR = REPO_DIR / "infra" / "demo_store"
WORDPRESS_FILES_DIR = REPO_DIR / "docker" / "wordpress"

INSTANCE_TYPE = "t4g.small"
# Amazon Linux 2023 for arm64. EC2 reads this public parameter when it launches the
# instance, so the template never names an image and a newer one never replaces the store.
IMAGE_PARAMETER = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
DISK_GIB = 20
# The availability zones the instance can be put in: the region's first or its second.
ZONES = (1, 2)

# The addresses CloudFront reaches origins from, kept up to date by AWS.
CLOUDFRONT_PREFIX_LIST = "com.amazonaws.global.cloudfront.origin-facing"

# Where the instance keeps each release (`provision.sh`).
RELEASES_DIR = "/opt/cobro-inmediato/releases"
# The first run installs Docker, WordPress and WooCommerce: about ten minutes.
PROVISIONING_TIMEOUT = Duration.minutes(30)

# What the Systems Manager agent needs for Run Command and Session Manager, and nothing
# else of the account: the AWS-managed policy for this also reads every SSM parameter.
AGENT_ACTIONS = [
    "ssm:DescribeAssociation",
    "ssm:DescribeDocument",
    "ssm:GetDeployablePatchSnapshotForInstance",
    "ssm:GetDocument",
    "ssm:GetManifest",
    "ssm:ListAssociations",
    "ssm:ListInstanceAssociations",
    "ssm:PutComplianceItems",
    "ssm:PutConfigurePackageResult",
    "ssm:PutInventory",
    "ssm:UpdateAssociationStatus",
    "ssm:UpdateInstanceAssociationStatus",
    "ssm:UpdateInstanceInformation",
    "ssmmessages:CreateControlChannel",
    "ssmmessages:CreateDataChannel",
    "ssmmessages:OpenControlChannel",
    "ssmmessages:OpenDataChannel",
    "ec2messages:AcknowledgeMessage",
    "ec2messages:DeleteMessage",
    "ec2messages:FailMessage",
    "ec2messages:GetEndpoint",
    "ec2messages:GetMessages",
    "ec2messages:SendReply",
]


def plugin_excludes() -> list[str]:
    """The development files left out of the installed plugin, as in `make plugin-dist`."""
    lines = (PLUGIN_DIR / ".distignore").read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


class DemoStoreStack(Stack):
    """One small instance running the store in Docker, reachable only through CloudFront.

    Environment-agnostic, like the backend stack. Everything the store holds (orders, its
    connection to the backend) is on the instance's disk: deleting the stack deletes it.

    ``zone`` is 1 or 2: which of the region's first two availability zones the instance
    goes to. An account's first zone does not always offer the instance type. Changing it
    later replaces the instance.
    """

    def __init__(
        self, scope: Construct, construct_id: str, *, zone: int = 1, **kwargs: Any
    ) -> None:
        super().__init__(
            scope,
            construct_id,
            description="Cobro Inmediato for WooCommerce: demo store",
            **kwargs,
        )
        if zone not in ZONES:
            raise ValueError(f"zone must be one of {ZONES}, not {zone}")

        # --- Network ---------------------------------------------------------

        # Public subnets and no NAT gateway: the instance has a public address for its own
        # requests (Docker images, WordPress, the backend), and its security group decides
        # who reaches it. A subnet costs nothing; the second one is there to be chosen.
        self.vpc = ec2.Vpc(
            self,
            "Network",
            ip_addresses=ec2.IpAddresses.cidr("10.80.0.0/24"),
            max_azs=len(ZONES),
            nat_gateways=0,
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name="Public", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=26
                )
            ],
        )

        # The id of CloudFront's prefix list differs by region, and a context lookup would
        # tie the template to one account: it is asked for while the stack deploys.
        prefix_lists = custom_resources.AwsCustomResource(
            self,
            "CloudFrontAddresses",
            resource_type="Custom::CloudFrontPrefixList",
            on_update=custom_resources.AwsSdkCall(
                service="EC2",
                action="describeManagedPrefixLists",
                parameters={
                    "Filters": [{"Name": "prefix-list-name", "Values": [CLOUDFRONT_PREFIX_LIST]}]
                },
                physical_resource_id=custom_resources.PhysicalResourceId.of(CLOUDFRONT_PREFIX_LIST),
                output_paths=["PrefixLists.0.PrefixListId"],
            ),
            policy=custom_resources.AwsCustomResourcePolicy.from_statements(
                [
                    iam.PolicyStatement(
                        actions=["ec2:DescribeManagedPrefixLists"],
                        # The action cannot be limited to a resource.
                        resources=["*"],
                    )
                ]
            ),
            install_latest_aws_sdk=False,
            log_group=logs.LogGroup(
                self,
                "CloudFrontAddressesLogs",
                retention=logs.RetentionDays.ONE_MONTH,
                removal_policy=RemovalPolicy.DESTROY,
            ),
        )

        self.security_group = ec2.SecurityGroup(
            self,
            "StoreSecurityGroup",
            vpc=self.vpc,
            description="Cobro Inmediato demo store: http from CloudFront only",
            allow_all_outbound=True,
        )
        # No SSH and nothing from the internet at large: people get in through Session
        # Manager, and visitors through CloudFront.
        self.security_group.add_ingress_rule(
            ec2.Peer.prefix_list(prefix_lists.get_response_field("PrefixLists.0.PrefixListId")),
            ec2.Port.tcp(80),
            "http from CloudFront",
        )

        # --- What the instance installs --------------------------------------

        self.admin_password = secretsmanager.Secret(
            self,
            "AdminPassword",
            description="Password of the WordPress administrator (admin) of the demo store",
            generate_secret_string=secretsmanager.SecretStringGenerator(
                password_length=32, exclude_punctuation=True
            ),
            removal_policy=RemovalPolicy.DESTROY,
        )

        parts = {
            "store": s3_assets.Asset(self, "StoreFiles", path=str(STORE_FILES_DIR)),
            "wordpress": s3_assets.Asset(self, "WordPressFiles", path=str(WORDPRESS_FILES_DIR)),
            "plugin": s3_assets.Asset(
                self,
                "Plugin",
                path=str(PLUGIN_DIR),
                exclude=plugin_excludes(),
                ignore_mode=IgnoreMode.GIT,
            ),
        }
        # Names the three together: a new one makes the instance switch to it.
        release = hashlib.sha256(
            "|".join(f"{name}={asset.asset_hash}" for name, asset in parts.items()).encode()
        ).hexdigest()[:16]

        # --- Instance --------------------------------------------------------

        self.role = iam.Role(
            self,
            "StoreRole",
            assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
            description="Cobro Inmediato demo store: what its instance may do",
        )
        self.role.add_to_policy(
            # None of these actions can be limited to a resource.
            iam.PolicyStatement(sid="SystemsManagerAgent", actions=AGENT_ACTIONS, resources=["*"])
        )
        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="ReadAdminPassword",
                actions=["secretsmanager:GetSecretValue"],
                resources=[self.admin_password.secret_arn],
            )
        )
        self.role.add_to_policy(
            # These three objects, not the bucket: it holds the assets of every CDK app
            # of the account.
            iam.PolicyStatement(
                sid="ReadRelease",
                actions=["s3:GetObject"],
                resources=[
                    asset.bucket.arn_for_objects(asset.s3_object_key) for asset in parts.values()
                ],
            )
        )

        launch_template = ec2.LaunchTemplate(
            self,
            "StoreTemplate",
            machine_image=ec2.MachineImage.resolve_ssm_parameter_at_launch(IMAGE_PARAMETER),
            instance_type=ec2.InstanceType(INSTANCE_TYPE),
            role=self.role,
            security_group=self.security_group,
            # Instance credentials only with a session token, and only for the instance
            # itself: with one hop, a container (WordPress) cannot reach them.
            require_imdsv2=True,
            http_put_response_hop_limit=1,
            block_devices=[
                ec2.BlockDevice(
                    device_name="/dev/xvda",
                    volume=ec2.BlockDeviceVolume.ebs(
                        DISK_GIB,
                        encrypted=True,
                        volume_type=ec2.EbsDeviceVolumeType.GP3,
                        delete_on_termination=True,
                    ),
                )
            ],
        )
        # The template's first version, for good: a later change to the template (a new
        # CDK release is enough) must not replace the instance, which would wipe the store.
        subnet = self.vpc.public_subnets[zone - 1]
        self.instance = ec2.CfnInstance(
            self,
            "Store",
            launch_template=ec2.CfnInstance.LaunchTemplateSpecificationProperty(
                launch_template_id=launch_template.launch_template_id,
                version=launch_template.default_version_number,
            ),
            subnet_id=subnet.subnet_id,
            propagate_tags_to_volume_on_creation=True,
        )
        # Not before the subnet has its route to the internet.
        self.instance.node.add_dependency(subnet.internet_connectivity_established)

        # An address that survives a stop and start, because CloudFront finds the instance
        # by the name that goes with it.
        address = ec2.CfnEIP(self, "StoreAddress", domain="vpc")
        address.node.add_dependency(subnet.internet_connectivity_established)
        attachment = ec2.CfnEIPAssociation(
            self,
            "StoreAddressAttachment",
            allocation_id=address.attr_allocation_id,
            instance_id=self.instance.ref,
        )

        # --- CloudFront ------------------------------------------------------

        # CloudFront takes a name, not an address. EC2 gives every public address one:
        # ec2-198-51-100-7.compute-1.amazonaws.com in us-east-1 and
        # ec2-198-51-100-7.<region>.compute.amazonaws.com everywhere else.
        in_us_east_1 = CfnCondition(
            self, "InUsEast1", expression=Fn.condition_equals(Aws.REGION, "us-east-1")
        )
        origin_name = Fn.join(
            "",
            [
                "ec2-",
                Fn.join("-", Fn.split(".", address.attr_public_ip)),
                ".",
                Fn.condition_if(
                    in_us_east_1.logical_id,
                    f"compute-1.{Aws.URL_SUFFIX}",
                    f"{Aws.REGION}.compute.{Aws.URL_SUFFIX}",
                ).to_string(),
            ],
        )

        # HTTPS for visitors without a domain or a certificate of our own. Nothing is
        # cached: every page of a store depends on who asks, and a stale script after a
        # plugin update would be worse than the load of serving it again.
        self.distribution = cloudfront.Distribution(
            self,
            "StoreDistribution",
            comment="Cobro Inmediato demo store",
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.HttpOrigin(
                    origin_name,
                    protocol_policy=cloudfront.OriginProtocolPolicy.HTTP_ONLY,
                    read_timeout=Duration.seconds(60),
                ),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
                cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                # Passes the visitor's Host header on, so WordPress sees its own address.
                origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER,
                response_headers_policy=cloudfront.ResponseHeadersPolicy.SECURITY_HEADERS,
                compress=True,
            ),
            http_version=cloudfront.HttpVersion.HTTP2_AND_3,
            # North America (Mexico included) and Europe.
            price_class=cloudfront.PriceClass.PRICE_CLASS_100,
        )
        self.site_url = f"https://{self.distribution.distribution_domain_name}"

        # --- Provisioning ----------------------------------------------------

        # Systems Manager runs the script on the instance when this is created and every
        # time it changes, and the deployment waits for it: a stack that finished deploying
        # has a store that answers. The instance's own launch script is empty.
        provisioning = ssm.CfnAssociation(
            self,
            "StoreProvisioning",
            name="AWS-RunShellScript",
            targets=[
                ssm.CfnAssociation.TargetProperty(key="InstanceIds", values=[self.instance.ref])
            ],
            parameters={
                "commands": self._provisioning_commands(parts, release),
                "executionTimeout": [str(int(PROVISIONING_TIMEOUT.to_seconds()))],
            },
            wait_for_success_timeout_seconds=PROVISIONING_TIMEOUT.to_seconds(),
        )
        # The script needs the role's permissions, and CloudFront needs the address in
        # place before the script asks the store for a page through it.
        provisioning.node.add_dependency(self.role)
        provisioning.node.add_dependency(attachment)

        self._add_outputs()

    def _provisioning_commands(self, parts: dict[str, s3_assets.Asset], release: str) -> list[str]:
        """Fetch the release, unpack it and hand over to `provision.sh`.

        These lines are in the template and in Systems Manager's records: no secret in them.
        """
        commands = [
            "set -eu",
            "umask 022",
            f"export AWS_DEFAULT_REGION={Aws.REGION}",
            f'release="{RELEASES_DIR}/{release}"',
            'download="$(mktemp)"',
        ]
        for name, asset in parts.items():
            commands += [
                f'aws s3 cp --only-show-errors "{asset.s3_object_url}" "$download"',
                f'mkdir -p "$release/{name}"',
                f'python3 -m zipfile -e "$download" "$release/{name}"',
            ]
        commands += [
            'rm -f "$download"',
            f'COBRO_RELEASE_DIR="$release" COBRO_SITE_URL="{self.site_url}"'
            f' COBRO_ADMIN_SECRET_ID="{self.admin_password.secret_arn}"'
            ' bash "$release/store/provision.sh"',
        ]
        return commands

    def _add_outputs(self) -> None:
        CfnOutput(
            self,
            "StoreUrl",
            value=self.site_url,
            description="The demo store",
        )
        CfnOutput(
            self,
            "AdminUrl",
            value=f"{self.site_url}/wp-admin/",
            description="WordPress admin of the demo store: user admin",
        )
        CfnOutput(
            self,
            "AdminPasswordSecretArn",
            value=self.admin_password.secret_arn,
            description="Secrets Manager secret holding the password of the user admin",
        )
        CfnOutput(
            self,
            "InstanceId",
            value=self.instance.ref,
            description="The store's instance: aws ssm start-session --target <this>",
        )
