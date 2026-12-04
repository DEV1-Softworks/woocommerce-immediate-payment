"""The credentials key: who may use it, for what, and under which encryption context.

No function of the backend uses the key yet, so these tests build a small stack of their
own with two functions and name them in the key policy.
"""

from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk import aws_sns as sns
from aws_cdk.assertions import Template

from stacks.backend_code import load_deployment
from stacks.backend_function import BackendFunction
from stacks.credentials_key import ADMIN_ACTIONS, CredentialsKey
from tests.support import TEST_CONTEXT

API_KEY = "pey_api_key"
WEBHOOK_SECRET = "pey_webhook_secret"
# Actions that read or produce plaintext, or that hand that ability to someone else.
USE_ACTIONS = ("Encrypt", "Decrypt", "ReEncrypt", "GenerateDataKey", "CreateGrant", "Sign")


class _KeyStack(cdk.Stack):
    def __init__(self, scope: cdk.App) -> None:
        super().__init__(scope, "TestKey")
        topic = sns.Topic(self, "AlarmTopic")
        module = "cobro_inmediato.handlers.status"
        self.connect = BackendFunction(self, "connect", module=module, alarm_topic=topic)
        self.webhook = BackendFunction(self, "pey_webhook", module=module, alarm_topic=topic)
        self.bystander = BackendFunction(self, "bystander", module=module, alarm_topic=topic)
        self.key = CredentialsKey(
            self,
            "StoreCredentialsKey",
            purposes=(API_KEY, WEBHOOK_SECRET),
            alias="alias/test/store-credentials",
            removal_policy=cdk.RemovalPolicy.RETAIN,
        )


@pytest.fixture
def stack() -> _KeyStack:
    return _KeyStack(cdk.App(context=TEST_CONTEXT))


def key_statements(stack: cdk.Stack) -> list[dict[str, Any]]:
    keys = Template.from_stack(stack).find_resources("AWS::KMS::Key")
    assert len(keys) == 1
    statements: list[dict[str, Any]] = next(iter(keys.values()))["Properties"]["KeyPolicy"][
        "Statement"
    ]
    return statements


def actions_of(statement: dict[str, Any]) -> list[str]:
    actions = statement["Action"]
    return [actions] if isinstance(actions, str) else list(actions)


def role_of(function: BackendFunction, stack: cdk.Stack) -> dict[str, Any]:
    resolved: dict[str, Any] = stack.resolve(function.role.role_arn)
    return resolved


# --- With nobody named -------------------------------------------------------------


def test_with_nobody_named_the_policy_only_lets_the_account_administer(stack: _KeyStack) -> None:
    statements = key_statements(stack)

    assert len(statements) == 1
    statement = statements[0]
    assert statement["Effect"] == "Allow"
    assert sorted(actions_of(statement)) == sorted(ADMIN_ACTIONS)
    assert "Condition" not in statement
    # The account itself, so that IAM decides who administers. Never "*".
    assert list(statement["Principal"]) == ["AWS"]
    assert ":root" in str(statement["Principal"]["AWS"])


@pytest.mark.parametrize("action", ADMIN_ACTIONS)
def test_no_administrative_action_can_use_the_key_or_delegate_its_use(action: str) -> None:
    assert action.startswith("kms:")
    assert action != "kms:*"
    # A wildcard must not reach a cryptographic action or `kms:CreateGrant`.
    prefix = action.removeprefix("kms:").removesuffix("*")
    for use in USE_ACTIONS:
        assert not use.startswith(prefix), f"{action} covers kms:{use}"


def test_the_key_rotates_and_has_an_alias(stack: _KeyStack) -> None:
    template = Template.from_stack(stack)

    template.has_resource_properties(
        "AWS::KMS::Key", {"EnableKeyRotation": True, "PendingWindowInDays": 30}
    )
    template.has_resource_properties(
        "AWS::KMS::Alias", {"AliasName": "alias/test/store-credentials"}
    )


# --- With functions named ----------------------------------------------------------


def test_a_named_function_gets_one_statement_per_action(stack: _KeyStack) -> None:
    stack.key.allow(stack.connect, encrypt=[API_KEY, WEBHOOK_SECRET])
    stack.key.allow(stack.webhook, decrypt=[WEBHOOK_SECRET, API_KEY], encrypt=[WEBHOOK_SECRET])

    by_sid = {statement["Sid"]: statement for statement in key_statements(stack)}

    assert set(by_sid) == {
        "AccountAdministersTheKey",
        "ConnectEncrypts",
        "PeyWebhookEncrypts",
        "PeyWebhookDecrypts",
    }
    expected = {
        "ConnectEncrypts": ("kms:Encrypt", stack.connect, [API_KEY, WEBHOOK_SECRET]),
        "PeyWebhookEncrypts": ("kms:Encrypt", stack.webhook, [WEBHOOK_SECRET]),
        "PeyWebhookDecrypts": ("kms:Decrypt", stack.webhook, [API_KEY, WEBHOOK_SECRET]),
    }
    for sid, (action, function, purposes) in expected.items():
        statement = by_sid[sid]

        assert statement["Effect"] == "Allow"
        assert actions_of(statement) == [action]
        assert statement["Principal"] == {"AWS": role_of(function, stack)}
        assert statement["Condition"]["StringEquals"] == {"kms:EncryptionContext:purpose": purposes}


def test_every_use_of_the_key_requires_the_backend_encryption_context(stack: _KeyStack) -> None:
    stack.key.allow(stack.connect, encrypt=[API_KEY], decrypt=[API_KEY])

    uses = [s for s in key_statements(stack) if s["Sid"] != "AccountAdministersTheKey"]

    assert len(uses) == 2
    for statement in uses:
        assert statement["Condition"] == {
            # One of the purposes this function was given...
            "StringEquals": {"kms:EncryptionContext:purpose": [API_KEY]},
            # ...for some store...
            "Null": {"kms:EncryptionContext:store_id": "false"},
            # ...and no pair that the backend does not send.
            "ForAllValues:StringEquals": {"kms:EncryptionContextKeys": ["purpose", "store_id"]},
        }


def test_only_the_named_functions_appear_in_the_policy(stack: _KeyStack) -> None:
    stack.key.allow(stack.connect, encrypt=[API_KEY])

    principals = [
        statement["Principal"]
        for statement in key_statements(stack)
        if statement["Sid"] != "AccountAdministersTheKey"
    ]

    assert principals == [{"AWS": role_of(stack.connect, stack)}]
    assert role_of(stack.bystander, stack) not in [p["AWS"] for p in principals]


def test_no_statement_uses_a_wildcard_principal_or_a_broad_action(stack: _KeyStack) -> None:
    stack.key.allow(stack.connect, encrypt=[API_KEY, WEBHOOK_SECRET])
    stack.key.allow(stack.webhook, decrypt=[WEBHOOK_SECRET])

    for statement in key_statements(stack):
        assert statement["Principal"] != "*"
        assert statement["Principal"].get("AWS") != "*"
        if statement["Sid"] != "AccountAdministersTheKey":
            assert set(actions_of(statement)) <= {"kms:Encrypt", "kms:Decrypt"}


def test_the_function_learns_the_key_and_its_role_gets_no_kms_statement(stack: _KeyStack) -> None:
    stack.key.allow(stack.connect, encrypt=[API_KEY])
    template = Template.from_stack(stack)

    with_key = [
        function["Properties"]["Environment"]["Variables"]["CREDENTIALS_KEY_ID"]
        for function in template.find_resources("AWS::Lambda::Function").values()
        if "CREDENTIALS_KEY_ID" in function["Properties"]["Environment"]["Variables"]
    ]
    assert with_key == [stack.resolve(stack.key.key.key_arn)]
    # The key policy names the role, which is enough within one account. Nothing on the role
    # itself mentions KMS, so nothing there can be widened by mistake.
    for policy in template.find_resources("AWS::IAM::Policy").values():
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]:
            assert not any(action.startswith("kms:") for action in actions_of(statement))


# --- Misuse ------------------------------------------------------------------------


def test_an_unknown_purpose_is_refused(stack: _KeyStack) -> None:
    with pytest.raises(ValueError, match="unknown credential purposes"):
        stack.key.allow(stack.connect, decrypt=[API_KEY, "store_secret"])

    assert len(key_statements(stack)) == 1


def test_allowing_nothing_is_refused(stack: _KeyStack) -> None:
    with pytest.raises(ValueError, match="nothing to encrypt or decrypt"):
        stack.key.allow(stack.connect)


def test_a_function_is_named_once(stack: _KeyStack) -> None:
    stack.key.allow(stack.connect, encrypt=[API_KEY])

    with pytest.raises(ValueError, match="already has its statements"):
        stack.key.allow(stack.connect, decrypt=[API_KEY])


def test_the_purposes_come_from_the_deployment_description() -> None:
    """The backend's ``CredentialKind`` is checked against the same list in its own tests."""
    assert load_deployment().credential_purposes == (API_KEY, WEBHOOK_SECRET)
