#!/usr/bin/env python3
"""CDK entry point: ``cdk deploy --all`` deploys every stack defined here.

Context (``-c name=value``):

- ``retainData=false``: delete the table and the encryption key with the stack. Only for
  throwaway deployments; by default both survive a ``cdk destroy``.
"""

import aws_cdk as cdk

from stacks.backend_stack import BackendStack

# Applied to every resource so the product's cost shows up under one tag.
TAGS = {"project": "cobro-inmediato"}

app = cdk.App()
retain_data = str(app.node.try_get_context("retainData")).lower() != "false"

BackendStack(app, "CobroInmediatoBackend", retain_data=retain_data, tags=TAGS)
app.synth()
