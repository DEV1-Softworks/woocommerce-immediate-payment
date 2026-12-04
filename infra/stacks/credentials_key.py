"""The KMS key that encrypts each store's credentials, and the policy that guards it."""

from collections.abc import Iterable, Sequence

from aws_cdk import Duration, RemovalPolicy
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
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
    """A symmetric key that only the functions named with ``allow`` can encrypt or decrypt with.

    The key policy is the whole story, on purpose:

    - The account gets the administrative actions and no cryptographic one. Since an IAM
      policy can only pass on what the key policy gives the account, no user or role can be
      granted decryption through IAM, however broad its policy is.
    - Each function is named in the key policy by its role, per action and per purpose. Its
      role carries no KMS statement at all.
    - Every statement requires the encryption context the backend uses: a ``store_id``, a
      ``purpose`` out of the allowed ones, and nothing else. A function that may decrypt
      webhook secrets cannot decrypt API keys, even with the ciphertext in hand.

    Whoever can change this policy, a named function's code or its role can still reach the
    credentials. Those are administrative actions, recorded in CloudTrail.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        purposes: Sequence[str],
        alias: str,
        removal_policy: RemovalPolicy,
    ) -> None:
        super().__init__(scope, construct_id)
        self._purposes = frozenset(purposes)
        self._allowed: set[str] = set()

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
                    conditions={
                        "StringEquals": {f"kms:EncryptionContext:{CONTEXT_PURPOSE}": purposes},
                        "Null": {f"kms:EncryptionContext:{CONTEXT_STORE}": "false"},
                        "ForAllValues:StringEquals": {
                            "kms:EncryptionContextKeys": [CONTEXT_PURPOSE, CONTEXT_STORE]
                        },
                    },
                )
            )
        function.function.add_environment(KEY_ID_VARIABLE, self.key.key_arn)


def _alphanumeric(name: str) -> str:
    """A statement id may only hold letters and digits."""
    return "".join(part.capitalize() for part in name.replace("-", "_").split("_") if part)
