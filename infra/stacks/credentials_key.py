"""The KMS key that encrypts each store's credentials, and the policy that guards it."""

from collections.abc import Iterable, Sequence

from aws_cdk import Duration, RemovalPolicy
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_sns as sns
from constructs import Construct

from stacks.backend_function import BackendFunction

# The environment variable through which a function learns which key to use.
# backend/src/cobro_inmediato/credentials.py reads it.
KEY_ID_VARIABLE = "CREDENTIALS_KEY_ID"

# The two pairs of the encryption context the backend sends with every call.
CONTEXT_STORE = "store_id"
CONTEXT_PURPOSE = "purpose"

# What the account's administrators may do with the key: manage it, never use it. This is
# the administrator list of the CDK with `kms:Create*` narrowed to `kms:CreateAlias`, which
# leaves out `kms:CreateGrant`: a grant is a second, quieter way of handing out decryption.
ADMIN_ACTIONS = [
    "kms:CancelKeyDeletion",
    "kms:CreateAlias",
    "kms:Delete*",
    "kms:Describe*",
    "kms:Disable*",
    "kms:Enable*",
    "kms:Get*",
    "kms:List*",
    "kms:Put*",
    "kms:Revoke*",
    "kms:ScheduleKeyDeletion",
    "kms:TagResource",
    "kms:UntagResource",
    "kms:Update*",
]


class CredentialsKey(Construct):
    """A symmetric key that only the principals named in its policy can encrypt or decrypt with.

    The key policy is the whole story, on purpose:

    - The account gets the administrative actions and no cryptographic one. Since an IAM
      policy can only pass on what the key policy gives the account, no user or role can be
      granted decryption through IAM, however broad its policy is.
    - Each function is named in the key policy by its role, per action and per purpose. Its
      role carries no KMS statement at all.
    - Every statement requires the encryption context the backend uses: a ``store_id``, a
      ``purpose`` out of the allowed ones, and nothing else. A function that may decrypt
      webhook secrets cannot decrypt API keys, even with the ciphertext in hand.

    One more principal is named: the break-glass role, for a person who has to read a
    credential by hand during an incident. It can decrypt and nothing else, it has to be
    assumed on purpose, and assuming or using it notifies the alarm topic.

    Whoever can change this policy, a named function's code or its role can still reach the
    credentials. Those are administrative actions, recorded in CloudTrail.

    ``break_glass_principals`` are the ARNs of the IAM users or roles that may assume the
    break-glass role. Without them, IAM decides: any principal of the account whose own
    policy allows ``sts:AssumeRole`` on it, which includes the account's administrators.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        purposes: Sequence[str],
        alias: str,
        removal_policy: RemovalPolicy,
        alarm_topic: sns.ITopic,
        break_glass_principals: Sequence[str] = (),
    ) -> None:
        super().__init__(scope, construct_id)
        self._purposes = frozenset(purposes)
        self._allowed: set[str] = set()
        for arn in break_glass_principals:
            if not arn.startswith("arn:") or ":iam::" not in arn:
                raise ValueError(f"'{arn}' is not the ARN of an IAM user or role")

        self.key = kms.Key(
            self,
            "Key",
            description="Cobro Inmediato: encrypts each store's Pey credentials",
            enable_key_rotation=True,
            pending_window=Duration.days(30),
            removal_policy=removal_policy,
            # Given a policy, the CDK uses it as it is, without its default `kms:*` statement.
            policy=iam.PolicyDocument(
                statements=[
                    iam.PolicyStatement(
                        sid="AccountAdministersTheKey",
                        principals=[iam.AccountRootPrincipal()],
                        actions=ADMIN_ACTIONS,
                        resources=["*"],
                    )
                ]
            ),
        )
        self.key.add_alias(alias)

        self.break_glass_role = iam.Role(
            self,
            "BreakGlassRole",
            description=(
                "Cobro Inmediato: decrypts a store's Pey credentials by hand, in an incident. "
                "Every use notifies the alarm topic."
            ),
            assumed_by=(
                iam.CompositePrincipal(*(iam.ArnPrincipal(arn) for arn in break_glass_principals))
                if break_glass_principals
                else iam.AccountRootPrincipal()
            ),
            # The shortest session IAM allows.
            max_session_duration=Duration.hours(1),
        )
        self.key.add_to_resource_policy(
            iam.PolicyStatement(
                sid="BreakGlassDecrypts",
                principals=[self.break_glass_role],
                actions=["kms:Decrypt"],
                resources=["*"],
                conditions=_backend_context(sorted(self._purposes)),
            )
        )
        self._notify_of_break_glass(alarm_topic)

    def _notify_of_break_glass(self, alarm_topic: sns.ITopic) -> None:
        """Tell the alarm topic when the break-glass role is assumed or decrypts.

        Both events come from CloudTrail, so the account needs a trail that records
        management events. Two events are watched because either can be missing: a trail
        may leave KMS events out, and a role assumed through the global STS endpoint is
        recorded in us-east-1, not in this stack's region.
        """
        role_arn = self.break_glass_role.role_arn
        rule = events.Rule(
            self,
            "BreakGlassUsed",
            description="Cobro Inmediato: the break-glass role for store credentials was used",
            event_pattern=events.EventPattern(
                source=["aws.sts", "aws.kms"],
                detail_type=["AWS API Call via CloudTrail"],
                detail={
                    "$or": [
                        {
                            "eventSource": ["sts.amazonaws.com"],
                            "eventName": ["AssumeRole"],
                            "requestParameters": {"roleArn": [role_arn]},
                        },
                        {
                            "eventSource": ["kms.amazonaws.com"],
                            "eventName": ["Decrypt"],
                            "userIdentity": {
                                "sessionContext": {"sessionIssuer": {"arn": [role_arn]}}
                            },
                        },
                    ]
                },
            ),
        )

        def field(path: str) -> str:
            return events.EventField.from_path(f"$.detail.{path}")

        rule.add_target(
            targets.SnsTopic(
                alarm_topic,
                message=events.RuleTargetInput.from_text(
                    "The break-glass role for store credentials was used: "
                    f"{field('eventName')} by {field('userIdentity.arn')} "
                    f"from {field('sourceIPAddress')} at {field('eventTime')}. "
                    "If nobody did this on purpose, treat the Pey credentials of every store "
                    "as exposed."
                ),
            )
        )

    def allow(
        self,
        function: BackendFunction,
        *,
        encrypt: Iterable[str] = (),
        decrypt: Iterable[str] = (),
    ) -> None:
        """Let a function encrypt and decrypt credentials of the given purposes.

        Also tells the function which key to use. Call it once per function.
        """
        name = function.node.id
        if name in self._allowed:
            raise ValueError(f"'{name}' already has its statements in the key policy")
        requested = {"Encrypt": sorted(set(encrypt)), "Decrypt": sorted(set(decrypt))}
        if not any(requested.values()):
            raise ValueError(f"'{name}' was given nothing to encrypt or decrypt")
        unknown = {p for purposes in requested.values() for p in purposes} - self._purposes
        if unknown:
            raise ValueError(
                f"unknown credential purposes {sorted(unknown)}: they are listed in deployment.json"
            )

        self._allowed.add(name)
        for operation, purposes in requested.items():
            if not purposes:
                continue
            self.key.add_to_resource_policy(
                iam.PolicyStatement(
                    sid=f"{_alphanumeric(name)}{operation}s",
                    principals=[function.role],
                    actions=[f"kms:{operation}"],
                    resources=["*"],
                    conditions=_backend_context(purposes),
                )
            )
        function.function.add_environment(KEY_ID_VARIABLE, self.key.key_arn)


def _backend_context(purposes: list[str]) -> dict[str, dict[str, object]]:
    """Conditions that hold only for the encryption context the backend sends.

    One of the given purposes, for some store, and no other pair.
    """
    return {
        "StringEquals": {f"kms:EncryptionContext:{CONTEXT_PURPOSE}": purposes},
        "Null": {f"kms:EncryptionContext:{CONTEXT_STORE}": "false"},
        "ForAllValues:StringEquals": {
            "kms:EncryptionContextKeys": [CONTEXT_PURPOSE, CONTEXT_STORE]
        },
    }


def _alphanumeric(name: str) -> str:
    """A statement id may only hold letters and digits."""
    return "".join(part.capitalize() for part in name.replace("-", "_").split("_") if part)
