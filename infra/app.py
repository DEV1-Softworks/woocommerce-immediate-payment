#!/usr/bin/env python3
"""CDK entry point: ``cdk deploy --all`` deploys every stack defined here."""

import aws_cdk as cdk

from stacks.backend_stack import BackendStack

# Applied to every resource so the product's cost shows up under one tag.
TAGS = {"project": "cobro-inmediato"}

app = cdk.App()
BackendStack(app, "CobroInmediatoBackend", tags=TAGS)
app.synth()
