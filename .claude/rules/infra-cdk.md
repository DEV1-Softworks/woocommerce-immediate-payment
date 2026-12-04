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
- Alarms: Lambda errors, DLQ depth > 0, Pey 5xx rate.
- When `cdk synth` reports unconfigured feature flags, set them explicitly in `cdk.json`.
- Test security-relevant properties with `aws_cdk.assertions` (encryption, IAM scope, PITR,
  no public access), not just that the stack synthesizes.
- Note every resource that costs money in the docs; the demo must stay up until 2027-01-31.
