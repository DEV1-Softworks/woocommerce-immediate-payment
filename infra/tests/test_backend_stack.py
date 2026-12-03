"""Synthesis tests for the backend stack."""

import aws_cdk as cdk
from aws_cdk.assertions import Template

from stacks.backend_stack import BackendStack


def test_backend_stack_synthesizes_without_a_fixed_environment() -> None:
    app = cdk.App()

    stack = BackendStack(app, "TestBackend")
    template = Template.from_stack(stack).to_json()

    assert template["Description"] == "Cobro Inmediato for WooCommerce: payment backend"
    assert cdk.Token.is_unresolved(stack.account)
    assert cdk.Token.is_unresolved(stack.region)
