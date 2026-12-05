#!/usr/bin/env python3
"""CDK entry point: ``cdk deploy --all`` deploys every stack defined here.

Context (``-c name=value``):

- ``retainData=false``: delete the table and the encryption key with the stack. Only for
  throwaway deployments; by default both survive a ``cdk destroy``.
- ``breakGlassPrincipals=<arn>,<arn>``: the IAM users or roles that may assume the role that
  decrypts store credentials by hand. By default, any principal of the account that IAM
  allows to assume it.
- ``demoStore=false``: leave the demo store out. The backend needs nothing from it.
- ``demoStoreZone=2``: put the demo store's instance in the region's second availability
  zone instead of the first, for an account whose first zone does not offer the instance
  type. Give it on every deployment: without it the instance moves back, and is replaced.
"""

import aws_cdk as cdk

from stacks.backend_stack import BackendStack
from stacks.demo_store_stack import DemoStoreStack

# Applied to every resource so the product's cost shows up under one tag.
TAGS = {"project": "cobro-inmediato"}

app = cdk.App()
retain_data = str(app.node.try_get_context("retainData")).lower() != "false"

break_glass_principals = [
    arn.strip()
    for arn in str(app.node.try_get_context("breakGlassPrincipals") or "").split(",")
    if arn.strip()
]

BackendStack(
    app,
    "CobroInmediatoBackend",
    retain_data=retain_data,
    break_glass_principals=break_glass_principals,
    tags=TAGS,
)
if str(app.node.try_get_context("demoStore")).lower() != "false":
    DemoStoreStack(
        app,
        "CobroInmediatoDemoStore",
        zone=int(app.node.try_get_context("demoStoreZone") or 1),
        tags=TAGS,
    )
app.synth()
