"""Shared by the template tests."""

# Docker bundling and asset copying are skipped: these tests only read the template.
TEST_CONTEXT = {"aws:cdk:bundling-stacks": [], "aws:cdk:disable-asset-staging": True}
