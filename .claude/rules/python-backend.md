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
  tests in `tests/`, operator CLIs in `scripts/`. Everything under `src/` is bundled into the
  Lambda package; `local_adapter/` (the local stand-in for API Gateway) is not.
- `src/cobro_inmediato/deployment.json` is the single description of the table keys, the
  functions and the HTTP routes. CDK and the local adapter both read it. To add an endpoint:
  add the route (and the function, if new) there, write `handlers/<function>.py` exposing
  `handler`, and grant the function what it needs in `infra/stacks/backend_stack.py`.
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
- Pey client: 5 s connect and 15 s total timeouts; retries with backoff only for GET, honouring
  `Retry-After`; a POST is never retried. `PEY_MODE=fake` selects `FakePeyClient`.
- State changes that must happen once (charge creation, webhook dedup, nonces, status
  transitions) use DynamoDB conditional writes, not read-then-write.
- Single table. Item families: `STORE#`, `CHARGE#`, `ORDER#{store}#{order}`, `WEBHOOK#`
  (TTL 72 h), `NONCE#` (TTL 10 min), `ONBOARDING#` (TTL 72 h). TTL attribute is `ttl`. A GSI
  lists charges by status and `expires_at`.
