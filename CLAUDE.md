# Cobro Inmediato for WooCommerce

WordPress plugin plus AWS backend for instant CoDi payments through the Pey API. It is an entry
for the Pey WordPress Bounty (Hackatón México 2026) and the result is ceded to Pey, so build it
as a product Pey can run from its own AWS account with one `cdk deploy`, never as a demo.

## Hard constraints (bounty eligibility)

- Everything deploys with AWS CDK (`infra/`, Python).
- APIs are API Gateway + Lambda with the functions written in Python (`backend/`).
- Data lives in DynamoDB.
- The plugin (`plugin/cobro-inmediato/`, PHP) never calls Pey and never stores a Pey API key or
  webhook secret. Every Pey call and every Pey webhook goes through the Python backend.
- Product name "Cobro Inmediato for WooCommerce", slug and text domain `cobro-inmediato`. The
  product, plugin and slug names must not contain "pey" or "CoDi"; descriptions may mention them.
- License: GPL-2.0-or-later for the whole repo.

## Layout

- `backend/`: Python 3.13 Lambdas (uv, ruff, mypy --strict, pytest). `docker/`: local store.
- `infra/`: CDK app in Python (backend, demo store). `docs/`, `HANDOVER.md`: documentation.
- `plugin/cobro-inmediato/`: the WordPress plugin (PHP 8.2+, WooCommerce 9+). `e2e/`: Playwright.

## Commands

`make help` lists every target. Keep this list in sync when a feature adds one.

- `make setup`: install from lock files. `make fmt`. `make synth` (needs Docker). `make plugin-dist`.
- AWS (`docs/deployment.md`): `make cdk-bootstrap`; `deploy`; `destroy`; `rehearse-demo-store` (provisioning, no AWS).
  `own-server-store SITE_URL=https://..`: the demo store on a server with its own proxy, not AWS.
- `make up` / `down` / `reset`: local store (:8080, backend :8787). Then `smoke`; `restart-backend`; `wp CMD=..`; `onboarding-code`; `connect-store`; `simulate-payment ORDER=7`; `e2e`; `real-mode` / `fake-mode` (`docs/local-development.md`).
- `make lint`: ruff + mypy (backend, infra); PHP lint + PHPCS + PHPStan (plugin); shellcheck; tsc. `make test`:
  pytest (backend, infra), PHPUnit (plugin). Per component: `lint-backend`, etc. `make i18n`: plugin texts.
- One test: `cd backend && uv run pytest tests/test_x.py::test_name`. Pey spec: `make pey-spec-diff`.

## Security rules (full list in `.claude/rules/security.md`)

- The Pey API key and Pey webhook secret exist only in the request that sets them, KMS-encrypted in
  DynamoDB, and in Lambda memory for one call. Never in WordPress, logs, errors or CDK outputs.
- Never retry a POST to Pey. Idempotency is local, through DynamoDB conditional writes.
- Never fulfil an order from a webhook payload alone: confirm with `GET /transaction/{id}`.
- Verify the signature of every inbound request before parsing it, and dedup by `webhook-id`.
- No secrets in git, CDK context or `cdk.json`. The repository is public.

## Pey API

Production only, no sandbox (`.claude/rules/pey-api.md`); every call goes through `pey_client`.
Where the docs are silent: model defensively, mark `TODO(pey-docs)`, add to `docs/known-gaps.md`.

## Git workflow (strict)

- `master` is production, `develop` is integration. Never create or use a branch named `main`.
- Work on `feature/<short-name>` cut from the latest `develop`. One PR per feature, targeting
  `develop`. No stacked PRs.
- Conventional Commits, small and granular, no WIP commits.
- The PR body lists: changes, tests, `TODO(pey-docs)` items, and what was left out.
- Merge your own PR with a merge commit once CI is fully green, except these features, which
  wait for the owner's review: `store-auth-and-onboarding`, `pey-webhooks-and-confirmation`,
  `plugin-notify-receiver`, `key-storage-kms`.
- Release: `release/x.y.z` into `master`, back-merge into `develop`, tag `vX.Y.Z`.
