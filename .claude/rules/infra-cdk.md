---
paths:
  - "infra/**"
---

# Infrastructure (AWS CDK, Python)

- CDK v2 in Python. Stacks live in `infra/stacks/`; `app.py` only wires them. `make synth` and
  `make test-infra` must pass. The CDK CLI is pinned in `package.json`, Python dependencies in
  `uv.lock`.
- Stacks are environment-agnostic: no account id or region in code, and no context lookups
  (`cdk.context.json` is gitignored), so Pey can deploy into any account with `cdk deploy`.
- No secrets in CDK context, code, `cdk.json`, environment variables or stack outputs.
  Generated secrets go to Secrets Manager; Pey credentials are never known to CDK at all.
- Lambdas: Python 3.13, arm64, packaged with `PythonFunction` (aws-lambda-python-alpha). One
  IAM role per function, granted only the actions and resources it uses. The KMS key policy is
  scoped to the functions that encrypt or decrypt store credentials.
- Create functions through `BackendFunction` (`stacks/backend_function.py`): it sets the role
  (own log group only), the log retention, the error alarm and the bundling. Functions and
  routes come from `backend/src/cobro_inmediato/deployment.json`; grants are added by name in
  `BackendStack`. Bump `BUNDLING_RECIPE` in `backend_code.py` when the bundling steps change.
- Store credentials key (`stacks/credentials_key.py`): a function may use it only after
  `self.credentials_key.allow(function, encrypt=[...], decrypt=[...])` in `BackendStack`,
  with purposes from `deployment.json`. Give each function the least it needs. Never use
  `key.grant*`, never add a `kms:` statement to a role, and never widen `ADMIN_ACTIONS`
  with a cryptographic action or `kms:CreateGrant`. The break-glass role is for people:
  decrypt-only, announced on the alarm topic. Do not give it more, and do not let a
  function or a pipeline assume it. `-c breakGlassPrincipals=<arn>,<arn>` names who may.
- `cdk synth` bundles in an arm64 Docker container (emulated on x86). Template tests skip
  bundling through `TEST_CONTEXT` in `tests/support.py`; reuse it in new tests.
- The table and the KMS key are retained on stack deletion unless `-c retainData=false`.
- DynamoDB: one on-demand table, point-in-time recovery on, TTL on the `ttl` attribute.
- HTTP API: throttling, payload limits and the Lambda authorizer on every store route. The
  authorizer and its identity headers come from `deployment.json`. Keep its result cache at
  0 seconds: a signature and its request id are good for one request.
- Table access goes through `_allow_items(function, actions, partitions)` in `BackendStack`,
  which limits a role to item families by `dynamodb:LeadingKeys`. Never `table.grant*`, and
  no `Scan` or `Query` for a function unless its statement cannot reach other stores' items.
  `tests/test_backend_stack.py` lists the exact permissions of every function: update it in
  the same commit as the grant.
- Queues and schedules come from `deployment.json` too (`_add_queues`, `_add_schedules`).
  Every queue has a dead-letter queue with an alarm on its first message, refuses plain
  HTTP, and feeds its consumer with partial batch failures on. Its visibility timeout is six
  times the consumer's. A function sends to a queue only through `_allow_sending`. A
  scheduled function is never retried by EventBridge or Lambda: the next tick is the retry.
- Alarms: Lambda errors, DLQ depth > 0, and Pey failing (`_add_pey_alarm`: the share of
  the Pey client's attempts that got a 5xx or no answer). The metric names and the
  `service` dimension are the ones in `backend/src/pey_client/metrics.py`; a test compares
  them. A function publishes metrics only because `BackendFunction` sets
  `POWERTOOLS_METRICS_NAMESPACE`. A new alarm goes into `docs/operations-runbook.md`.
- When `cdk synth` reports unconfigured feature flags, set them explicitly in `cdk.json`.
- Test security-relevant properties with `aws_cdk.assertions` (encryption, IAM scope, PITR,
  no public access), not just that the stack synthesizes.
- Note every resource that costs money in the docs; the demo must stay up until 2027-01-31.

## Demo store (`stacks/demo_store_stack.py`, `infra/demo_store/`)

`docs/deployment.md` describes it. Keep that page, the stack and the scripts in step.

- One `t4g.small` behind CloudFront, running the local store's containers without the
  backend. It knows nothing about the backend stack: an administrator connects it by hand,
  so no onboarding code and no Pey credential ever passes through CDK or the instance's
  provisioning.
- Everything the store holds is on the instance's disk, so nothing may replace the instance
  as a side effect. The image is `resolve:ssm:` in the launch template, never
  `MachineImage.latest_*` (CloudFormation resolves that again on every deployment). The
  instance uses the template's default version, and its user data stays the empty script
  the CDK writes. What runs on the instance changes through the association, not through
  the instance. `-c demoStoreZone=2` moves it to the region's second availability zone.
- The instance takes http from CloudFront's prefix list and nothing else: no SSH, no key
  pair. People use Session Manager. IMDSv2 with a hop limit of 1 keeps the instance's
  credentials from the containers.
- Its role: `AGENT_ACTIONS` (not the AWS-managed policy, which also reads every SSM
  parameter), the administrator's secret, and the three release objects by key. Never
  `asset.grant_read`: that is the whole bucket of the account's CDK assets.
- The administrator's password is generated by Secrets Manager and read on the instance.
  Never put `secret_value` in a template, an output or the association's commands.
- Provisioning is the SSM association: its commands fetch the three archives and run
  `infra/demo_store/provision.sh`, and the deployment waits for it. The script stays
  idempotent, prints no secret, pins what it downloads by checksum (both architectures)
  and ends by asking the store for a page through CloudFront.
- `infra/demo_store/compose.yml` uses the image tags and the WooCommerce version of
  `docker/compose.yml` (a test compares them). Plugin and settings are mounted read-only.
- No test deploys to AWS. `make rehearse-demo-store` (`infra/rehearsal/`) runs the
  association's commands in an Amazon Linux container with stand-ins for the AWS CLI and
  systemd; CI runs it on arm64. Extend its checks when provisioning gains a step.
- `docker/own-server/` is another home for the same store, on a server whose own reverse
  proxy ends HTTPS: `store.sh` runs `infra/demo_store/compose.yml` with a small override,
  without AWS. It is not a second way to deploy the product: the backend always deploys
  with the CDK. A change to `infra/demo_store/compose.yml` or `docker/wordpress/` changes
  that store too: the `own-server-store` job in CI starts it from scratch.
