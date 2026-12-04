#!/usr/bin/env python3
"""CDK entry point: ``cdk deploy --all`` deploys every stack defined here.

Context (``-c name=value``):

- ``retainData=false``: delete the table and the encryption key with the stack. Only for
  throwaway deployments; by default both survive a ``cdk destroy``.
- ``breakGlassPrincipals=<arn>,<arn>``: the IAM users or roles that may assume the role that
  decrypts store credentials by hand. By default, any principal of the account that IAM
  allows to assume it.
"""

import aws_cdk as cdk

from stacks.backend_stack import BackendStack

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
app.synth()
