"""The multi-tenant payment backend."""

from typing import Any

from aws_cdk import Stack
from constructs import Construct


class BackendStack(Stack):
    """HTTP API, Python Lambdas and DynamoDB table that sit between stores and Pey.

    Deliberately environment-agnostic (no account or region in code) so the
    operator can deploy it into any AWS account with a single ``cdk deploy``.
    """

    def __init__(self, scope: Construct, construct_id: str, **kwargs: Any) -> None:
        super().__init__(
            scope,
            construct_id,
            description="Cobro Inmediato for WooCommerce: payment backend",
            **kwargs,
        )
