"""What `make deploy` prints after deploying, and that it matches the stacks' outputs."""

import json
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

import next_steps
from stacks.backend_stack import BackendStack
from stacks.demo_store_stack import DemoStoreStack
from tests.support import TEST_CONTEXT

BACKEND = {
    "ApiUrl": "https://abc123.execute-api.mx-central-1.amazonaws.com",
    "TableName": "CobroInmediatoBackend-Table-1ABC",
    "AlarmTopicArn": "arn:aws:sns:mx-central-1:111122223333:CobroInmediatoBackend-AlarmTopic",
    "BreakGlassRoleArn": "arn:aws:iam::111122223333:role/break-glass",
}
STORE = {
    "StoreUrl": "https://d111111abcdef8.cloudfront.net",
    "AdminUrl": "https://d111111abcdef8.cloudfront.net/wp-admin/",
    "AdminPasswordSecretArn": (
        "arn:aws:secretsmanager:mx-central-1:111122223333:secret:AdminPassword-AbCdEf"
    ),
    "InstanceId": "i-0123456789abcdef0",
}


def test_both_stacks() -> None:
    text = next_steps.next_steps(
        {next_steps.BACKEND_STACK: BACKEND, next_steps.DEMO_STORE_STACK: STORE}
    )

    assert f"URL, for the plugin's connection page:  {BACKEND['ApiUrl']}" in text
    assert f"--region mx-central-1 --topic-arn {BACKEND['AlarmTopicArn']}" in text
    assert f"Store:     {STORE['StoreUrl']}" in text
    assert f"--secret-id {STORE['AdminPasswordSecretArn']} --query SecretString" in text
    assert "aws secretsmanager get-secret-value --region mx-central-1" in text
    assert f"scripts/issue_onboarding_code.py --table {BACKEND['TableName']}" in text
    assert "AWS_DEFAULT_REGION=mx-central-1 uv run python" in text
    assert "connect the demo store to the backend" in text


def test_backend_alone() -> None:
    text = next_steps.next_steps({next_steps.BACKEND_STACK: BACKEND})

    assert "Demo store" not in text
    assert "connect a store to the backend" in text


def test_demo_store_alone_says_nothing_about_a_backend_it_does_not_know() -> None:
    text = next_steps.next_steps({next_steps.DEMO_STORE_STACK: STORE})

    assert "Demo store" in text
    assert "Backend" not in text
    assert "onboarding" not in text


def test_no_known_stack() -> None:
    assert next_steps.next_steps({"Other": {"X": "y"}}) == (
        "No stack of this app is in the outputs file.\n"
    )


def test_command_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    outputs = tmp_path / "outputs.json"
    outputs.write_text(json.dumps({next_steps.DEMO_STORE_STACK: STORE}), encoding="utf-8")

    assert next_steps.main([str(outputs)]) == 0
    assert STORE["StoreUrl"] in capsys.readouterr().out

    assert next_steps.main([str(tmp_path / "missing.json")]) == 1
    assert "Could not read the outputs" in capsys.readouterr().err
    assert next_steps.main([]) == 2


def test_stack_names_are_the_ones_the_app_deploys() -> None:
    app = (Path(next_steps.__file__).parent / "app.py").read_text(encoding="utf-8")

    assert f'"{next_steps.BACKEND_STACK}"' in app
    assert f'"{next_steps.DEMO_STORE_STACK}"' in app


def test_the_outputs_it_reads_are_the_ones_the_stacks_have() -> None:
    backend_stack = BackendStack(cdk.App(context=TEST_CONTEXT), "B")
    store_stack = DemoStoreStack(cdk.App(context=TEST_CONTEXT), "S")
    backend = Template.from_stack(backend_stack).to_json()["Outputs"]
    store = Template.from_stack(store_stack).to_json()["Outputs"]

    assert set(BACKEND) <= set(backend)
    assert set(STORE) == set(store)
