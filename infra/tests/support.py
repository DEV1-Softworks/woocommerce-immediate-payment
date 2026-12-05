"""Shared by the template tests."""

import json
from pathlib import Path
from typing import Any

# Docker bundling and asset copying are skipped: these tests only read the template.
TEST_CONTEXT = {"aws:cdk:bundling-stacks": [], "aws:cdk:disable-asset-staging": True}


def deployed_context() -> dict[str, Any]:
    """`TEST_CONTEXT` on top of the feature flags of `cdk.json`.

    The flags change details of the template (a launch template's default user data, the
    lock on a VPC's default security group), so a test of such a detail reads the template
    a deployment would produce.
    """
    settings = json.loads((Path(__file__).resolve().parents[1] / "cdk.json").read_text("utf-8"))
    return {**settings["context"], **TEST_CONTEXT}
