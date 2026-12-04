"""The credentials key: who may use it, for what, and under which encryption context.

No function of the backend uses the key yet, so these tests build a small stack of their
own with two functions and name them in the key policy.
"""

from collections.abc import Sequence
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk import aws_sns as sns
from aws_cdk.assertions import Match, Template

from stacks.backend_code import load_deployment
from stacks.backend_function import BackendFunction
from stacks.credentials_key import ADMIN_ACTIONS, CredentialsKey
from tests.support import TEST_CONTEXT

API_KEY = "pey_api_key"
WEBHOOK_SECRET = "pey_webhook_secret"
# Actions that read or produce plaintext, or that hand that ability to someone else.
USE_ACTIONS = ("Encrypt", "Decrypt", "ReEncrypt", "GenerateDataKey", "CreateGrant", "Sign")


ADMIN = "AccountAdministersTheKey"
BREAK_GLASS = "BreakGlassDecrypts"
OPERATOR = "arn:aws:iam::111122223333:role/on-call"
SECURITY_LEAD = "arn:aws:iam::111122223333:user/security-lead"


class _KeyStack(cdk.Stack):
    def __init__(self, scope: cdk.App, *, break_glass_principals: Sequence[str] = ()) -> None:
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
            alarm_topic=topic,
            break_glass_principals=break_glass_principals,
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


def function_statements(stack: cdk.Stack) -> list[dict[str, Any]]:
    """The statements that ``allow`` added: everything but the two that are always there."""
    return [s for s in key_statements(stack) if s["Sid"] not in (ADMIN, BREAK_GLASS)]


def role_of(function: BackendFunction, stack: cdk.Stack) -> dict[str, Any]:
    resolved: dict[str, Any] = stack.resolve(function.role.role_arn)
    return resolved


def break_glass_role(stack: cdk.Stack) -> tuple[str, dict[str, Any]]:
    roles = {
        logical_id: role
        for logical_id, role in Template.from_stack(stack).find_resources("AWS::IAM::Role").items()
        if "BreakGlass" in logical_id
    }
    assert len(roles) == 1
    logical_id, role = next(iter(roles.items()))
    return logical_id, dict(role)


# --- With nobody named -------------------------------------------------------------


def test_with_no_function_named_only_the_account_and_break_glass_appear(
    stack: _KeyStack,
) -> None:
    assert [statement["Sid"] for statement in key_statements(stack)] == [ADMIN, BREAK_GLASS]


def test_the_account_administers_the_key_and_cannot_use_it(stack: _KeyStack) -> None:
    statement = key_statements(stack)[0]

    assert statement["Sid"] == ADMIN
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
        ADMIN,
        BREAK_GLASS,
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

    uses = function_statements(stack)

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

    principals = [statement["Principal"] for statement in function_statements(stack)]

    assert principals == [{"AWS": role_of(stack.connect, stack)}]
    assert role_of(stack.bystander, stack) not in [p["AWS"] for p in principals]


def test_no_statement_uses_a_wildcard_principal_or_a_broad_action(stack: _KeyStack) -> None:
    stack.key.allow(stack.connect, encrypt=[API_KEY, WEBHOOK_SECRET])
    stack.key.allow(stack.webhook, decrypt=[WEBHOOK_SECRET])

    for statement in key_statements(stack):
        assert statement["Principal"] != "*"
        assert statement["Principal"].get("AWS") != "*"
        if statement["Sid"] != ADMIN:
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


# --- Break glass -------------------------------------------------------------------


def test_the_break_glass_role_can_decrypt_and_nothing_else(stack: _KeyStack) -> None:
    logical_id, _ = break_glass_role(stack)
    statement = key_statements(stack)[1]

    assert statement["Sid"] == BREAK_GLASS
    assert statement["Effect"] == "Allow"
    assert actions_of(statement) == ["kms:Decrypt"]
    assert statement["Principal"] == {"AWS": {"Fn::GetAtt": [logical_id, "Arn"]}}
    # Any purpose, and still only the context the backend uses.
    assert statement["Condition"] == {
        "StringEquals": {"kms:EncryptionContext:purpose": [API_KEY, WEBHOOK_SECRET]},
        "Null": {"kms:EncryptionContext:store_id": "false"},
        "ForAllValues:StringEquals": {"kms:EncryptionContextKeys": ["purpose", "store_id"]},
    }


def test_the_break_glass_role_has_no_permissions_of_its_own(stack: _KeyStack) -> None:
    logical_id, role = break_glass_role(stack)
    template = Template.from_stack(stack)

    assert "ManagedPolicyArns" not in role["Properties"]
    assert "Policies" not in role["Properties"]
    for policy in template.find_resources("AWS::IAM::Policy").values():
        assert {"Ref": logical_id} not in policy["Properties"]["Roles"]


def test_by_default_iam_decides_who_assumes_the_break_glass_role(stack: _KeyStack) -> None:
    _, role = break_glass_role(stack)
    statements = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]

    assert len(statements) == 1
    assert statements[0]["Action"] == "sts:AssumeRole"
    assert ":root" in str(statements[0]["Principal"]["AWS"])
    # One hour, the shortest session IAM allows.
    assert role["Properties"]["MaxSessionDuration"] == 3600


def test_listed_principals_are_the_only_ones_that_assume_the_break_glass_role() -> None:
    stack = _KeyStack(
        cdk.App(context=TEST_CONTEXT), break_glass_principals=[OPERATOR, SECURITY_LEAD]
    )

    _, role = break_glass_role(stack)
    statements = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]

    assert [statement["Action"] for statement in statements] == ["sts:AssumeRole"] * len(statements)
    principals = [statement["Principal"]["AWS"] for statement in statements]
    flattened = [
        arn for entry in principals for arn in ([entry] if isinstance(entry, str) else entry)
    ]
    assert sorted(flattened) == sorted([OPERATOR, SECURITY_LEAD])
    assert ":root" not in str(statements)


@pytest.mark.parametrize(
    "principal", ["*", "on-call", "111122223333", "arn:aws:sts::111122223333:assumed-role/x/y"]
)
def test_a_break_glass_principal_must_be_an_iam_arn(principal: str) -> None:
    with pytest.raises(ValueError, match="not the ARN of an IAM user or role"):
        _KeyStack(cdk.App(context=TEST_CONTEXT), break_glass_principals=[principal])


def test_using_the_break_glass_role_notifies_the_alarm_topic(stack: _KeyStack) -> None:
    logical_id, _ = break_glass_role(stack)
    role_arn = {"Fn::GetAtt": [logical_id, "Arn"]}
    template = Template.from_stack(stack)
    rules = template.find_resources("AWS::Events::Rule")

    assert len(rules) == 1
    rule = next(iter(rules.values()))["Properties"]
    assert rule["State"] == "ENABLED"
    assert rule["EventPattern"]["detail-type"] == ["AWS API Call via CloudTrail"]
    # Assuming the role and decrypting with it are both reported: see the construct.
    assert rule["EventPattern"]["detail"]["$or"] == [
        {
            "eventSource": ["sts.amazonaws.com"],
            "eventName": ["AssumeRole"],
            "requestParameters": {"roleArn": [role_arn]},
        },
        {
            "eventSource": ["kms.amazonaws.com"],
            "eventName": ["Decrypt"],
            "userIdentity": {"sessionContext": {"sessionIssuer": {"arn": [role_arn]}}},
        },
    ]
    topics = list(template.find_resources("AWS::SNS::Topic"))
    assert [target["Arn"] for target in rule["Targets"]] == [{"Ref": topics[0]}]
    # EventBridge is allowed to publish to the topic.
    template.has_resource_properties(
        "AWS::SNS::TopicPolicy",
        {
            "PolicyDocument": {
                "Statement": Match.array_with(
                    [
                        Match.object_like(
                            {
                                "Action": "sns:Publish",
                                "Principal": {"Service": "events.amazonaws.com"},
                            }
                        )
                    ]
                )
            }
        },
    )


def test_the_notification_names_who_did_what_and_carries_no_event_body(stack: _KeyStack) -> None:
    rules = Template.from_stack(stack).find_resources("AWS::Events::Rule")
    transformer = next(iter(rules.values()))["Properties"]["Targets"][0]["InputTransformer"]

    assert sorted(transformer["InputPathsMap"].values()) == [
        "$.detail.eventName",
        "$.detail.eventTime",
        "$.detail.sourceIPAddress",
        "$.detail.userIdentity.arn",
    ]
    assert "break-glass role" in transformer["InputTemplate"]


# --- Misuse ------------------------------------------------------------------------


def test_an_unknown_purpose_is_refused(stack: _KeyStack) -> None:
    with pytest.raises(ValueError, match="unknown credential purposes"):
        stack.key.allow(stack.connect, decrypt=[API_KEY, "store_secret"])

    assert function_statements(stack) == []


def test_allowing_nothing_is_refused(stack: _KeyStack) -> None:
    with pytest.raises(ValueError, match="nothing to encrypt or decrypt"):
        stack.key.allow(stack.connect)


def test_a_function_is_named_once(stack: _KeyStack) -> None:
    stack.key.allow(stack.connect, encrypt=[API_KEY])

    with pytest.raises(ValueError, match="already has its statements"):
        stack.key.allow(stack.connect, decrypt=[API_KEY])


def test_the_purposes_come_from_the_deployment_description() -> None:
    """The backend's ``CredentialKind`` is checked against the same list in its own tests."""
    assert load_deployment().credential_purposes == (
        API_KEY,
        WEBHOOK_SECRET,
        "store_secret",
        "notify_secret",
    )
