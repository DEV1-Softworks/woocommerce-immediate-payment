---
paths:
  - "backend/**"
---

# Python backend

- Python 3.13 on arm64 Lambda. Dependencies are managed with uv: add them with `uv add` (or
  `uv add --dev`) and commit `uv.lock`. CI installs with `uv sync --locked`.
- `make lint-backend` (ruff, ruff format, mypy --strict) and `make test-backend` (pytest) must
  pass. Ruff is configured in the root `ruff.toml`. No `# type: ignore` without an error code.
- Layout: application code in `src/cobro_inmediato/`, the Pey client in `src/pey_client/`,
  tests in `tests/` (shared fixtures in `tests/support.py`), operator CLIs in `scripts/`.
  Everything under `src/` is bundled into the Lambda package; `local_adapter/` (the local
  stand-in for API Gateway, its authorizer, the queue event sources and the schedule) is not.
- `src/cobro_inmediato/deployment.json` is the single description of the table keys, the
  functions, the HTTP routes, the queues and the schedules. CDK and the local adapter both
  read it. To add an endpoint: add the route (and the function, if new) there, write
  `handlers/<function>.py` exposing `handler`, and grant the function what it needs in
  `infra/stacks/backend_stack.py`. A function is run by routes, by one queue or by one
  schedule, never by two of them.
- Handlers use the Powertools `APIGatewayHttpResolver` and `Logger`. Bodies can arrive
  base64-encoded (`isBase64Encoded`): decode before verifying a signature over the raw body.
- Libraries: `aws-lambda-powertools` (Logger with redaction, Tracer, Metrics, event handler,
  parameters), `httpx`, the official `standardwebhooks` library, `boto3`. Tests mock AWS with
  `moto`.
- Money is `Decimal` or integer centavos, never `float`. Pey sends and expects JSON numbers
  in pesos: decode with `parse_float=Decimal` and convert at the client boundary.
- No `print()` (ruff T20) outside `scripts/`. Log through the Powertools Logger, and never log
  request bodies or headers of `/stores/connect`, decrypted secrets, or unmasked Pey
  transaction metadata (it carries the payer's CLABE).
- Datetimes are timezone-aware UTC (ruff DTZ).
- Pey client (`src/pey_client/`): the only code that talks to Pey. Build one per call with
  `create_pey_client(api_key)` and close it (`with`). 5 s connect and 15 s total budget;
  retries with backoff only for GET, honouring `Retry-After`; a POST is never retried, so
  after a failed POST read the docstring of `pey_client/errors.py` to tell "not created" from
  "unknown". Amounts are `Decimal` pesos with two decimals; `to_centavos` / `from_centavos`
  convert. Run free text through `normalize_concept` before using it as a concept.
- `PEY_MODE=fake` selects `FakePeyClient` (default is `live`; the fake refuses to run in
  Lambda). Tests build their own `FakePeyApi` and play the payer with `pay_qr`, `pay_push`
  and `pay_link`; `api.calls` proves whether Pey was called.
- Local payments (`local_adapter/fake_pey.py`, `docs/local-development.md`): in fake mode
  the adapter serves `/_fake-pey`, which pays an order's current instrument at the fake and
  delivers `FakePayment.webhook_body()` to the real webhook route, signed with the store's
  Pey webhook secret. It must never write to a charge: closing one stays with
  `Confirmation`. Local-only paths go through `LocalApi.add_local_route`, outside `/v1`,
  and are registered only when `pey_mode()` is `fake`.
- The client counts every attempt in `pey_client/metrics.py` (`PeyAttempts`,
  `PeyFailures`: a 5xx or no answer), which the alarm on Pey reads. Keep it one series: no
  store, operation or id as a dimension. Publishing must never raise: after a POST the
  caller still has to record Pey's answer. Nothing is published where
  `POWERTOOLS_METRICS_NAMESPACE` is unset (tests, the local stack).
- The client logs to the stdlib logger `pey_client` (operation, status, Pey error type and
  request id only). Its errors never carry the key, a body or Pey's free-text message; keep
  it that way, and never attach an httpx exception or response to an error.
- `tests/contract/` checks the client and the fake against `pey-openapi.json`, an unmodified
  copy of Pey's spec. When a Pey call or the fake changes, extend those tests. Refresh the
  snapshot with `make pey-spec-diff` as the guide, and bump `SPEC_VERSION`.
- Store routes (`"auth": "store"` in `deployment.json`) sit behind the Lambda authorizer
  (`handlers/authorizer.py`), which never sees the body: it verifies the signature over the
  method, path and body hash (`store_auth.py`, `docs/store-api.md`). The function behind
  must call `store_auth.signed_body(event)` before parsing, take the store id from its
  result and refuse a path that names another store. Never read the body of a store route
  any other way, and never cache the authorizer's answer.
- HTTP helpers in `cobro_inmediato/api.py`: decode bodies with `json_object` (size limit,
  exact field list), refuse with `ApiError`, and wrap every `handler` in `guarded(...)`, so
  an unexpected exception reaches the log as a class and a line, without its message. A new
  error class goes in `safe=` only if its message can never hold request data.
- Stores (`cobro_inmediato/stores.py`): `store_directory()` owns the `STORE#`, `ONBOARDING#`
  and `NONCE#` items. An onboarding code is a `Secret`, only its hash is stored, and every
  way it can be wrong gets the same answer. Writes that belong together go in one
  transaction, with credentials sealed by `CredentialVault.seal`.
- A store's Pey API key is written by `connect` and by nothing else. Never let a signed
  store route take or change one: `store_secret` lives in WordPress, and the key decides
  whose account is paid. The same goes for `site_url`.
- Store credentials (`cobro_inmediato/credentials.py`): `credential_vault()` is the only way
  to store or read a Pey API key, a Pey webhook secret, a `store_secret` or a
  `notify_secret`; they are `CREDENTIAL#<purpose>` items under their `STORE#`. `get` is one
  `kms:Decrypt` per call, by design: never cache its result or keep it in a module global.
  Wrap any secret in `Secret` the moment it enters the process and call `reveal()` inline
  where it is consumed (`create_pey_client(secret.reveal())`), not into a local variable:
  tracebacks carry locals. A new kind of credential is a new `CredentialKind` plus its
  purpose in `deployment.json`. Never chain a botocore exception to an error: it holds the
  request.
- Charges (`cobro_inmediato/charges.py`, `handlers/charges.py`, `docs/charges.md`): one
  charge per order, claimed with a conditional write of the `ORDER#` item; a charge holds
  instruments (QR, push, link). Anything that asks Pey to create something follows one
  order: read, record the intention (`creating`) with a conditional write, call Pey once,
  record the outcome. Never call Pey before the intention is saved, never create a second
  charge for an order, and never send again an instrument whose outcome is unknown.
  Change a charge only through `ChargeBook.save(read, changed)`, which checks the version
  and refuses a closed charge. A buyer's phone number is never stored or logged, only its
  last four digits. Time in the handler comes from `_now()`, so tests can move it.
- Confirmation (`cobro_inmediato/confirmation.py`, `docs/payment-confirmation.md`): the
  only code that closes a charge. A webhook or the clock is a reason to ask Pey, never
  evidence: `handlers/pey_webhooks.py` takes only an event type and an id from a verified
  body, and `Confirmation` decides from Pey's answer (paid, belongs to the charge, same
  amount). Close a charge only through `ChargeBook.record_payment` or `expire`, and expire
  only after asking Pey about every instrument. A payment for a closed charge is recorded
  (`duplicate`, `late`) and never changes it. What `payableId` holds is undocumented: never
  refuse a payment on that field alone.
- Queues (`cobro_inmediato/queues.py`): `queues.send(name, message)` to enqueue, and a
  consumer's handler is `queues.consume(event, context, work, ...)`, which reports partial
  batch failures and spaces retries out. `work` raises `TryLaterError` for what may succeed
  later (its message is logged: no request data in it); any other exception is logged as a
  defect, class and line only. Messages carry ids, never a secret, a phone or a CLABE. A
  message can arrive twice: every consumer must be safe to repeat.
- Notifications (`handlers/notifier.py`, `docs/notifications.md`): one id per outcome of a
  charge (`<charge_id>.paid`), signed with `notify_secret` at delivery time. Keep the
  payload and the ids in step with that document: the plugin is written against it.
- State changes that must happen once (charge creation, webhook dedup, nonces, status
  transitions) use DynamoDB conditional writes, not read-then-write.
- Single table. Item families: `STORE#`, `CHARGE#` (with its `PAYMENT#` items),
  `ORDER#{store}#{order}`, `WEBHOOK#` (TTL 72 h), `NONCE#` (TTL 10 min), `ONBOARDING#`
  (TTL 72 h). TTL attribute is `ttl`. The `gsi1` index lists open charges by `expires_at`
  (`CHARGE#OPEN`), for the sweeper.
