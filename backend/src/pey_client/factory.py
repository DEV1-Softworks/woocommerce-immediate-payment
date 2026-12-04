"""Chooses between the real Pey client and the fake one.

``PEY_MODE`` is ``live`` unless it says ``fake``. The safe direction for a mistake is a
backend that fails to reach Pey, not one that reports orders as paid when no money moved:
so an unknown value is an error, and the fake refuses to run inside AWS Lambda.
"""

import os

from pey_client.client import PeyClient
from pey_client.errors import PeyConfigurationError
from pey_client.fake import FakePeyClient

MODE_VARIABLE = "PEY_MODE"
MODE_LIVE = "live"
MODE_FAKE = "fake"
# Set by the Lambda runtime in every deployed function.
_LAMBDA_MARKER = "AWS_LAMBDA_FUNCTION_NAME"


def pey_mode() -> str:
    """The mode this process runs in, read from ``PEY_MODE``."""
    mode = os.environ.get(MODE_VARIABLE, MODE_LIVE).strip().lower() or MODE_LIVE
    if mode not in (MODE_LIVE, MODE_FAKE):
        raise PeyConfigurationError(f"{MODE_VARIABLE} must be '{MODE_LIVE}' or '{MODE_FAKE}'")
    if mode == MODE_FAKE and os.environ.get(_LAMBDA_MARKER):
        raise PeyConfigurationError(
            f"{MODE_VARIABLE}={MODE_FAKE} is for local development and cannot run in AWS Lambda"
        )
    return mode


def create_pey_client(api_key: str) -> PeyClient:
    """Build the client for one store's API key. Close it when the call is done."""
    if pey_mode() == MODE_FAKE:
        return FakePeyClient(api_key)
    return PeyClient(api_key)
