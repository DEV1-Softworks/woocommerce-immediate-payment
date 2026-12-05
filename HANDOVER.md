# Handover

Cobro Inmediato for WooCommerce was built for the Pey WordPress Bounty (Hackatón México
2026), to be ceded to Pey. This page is for whoever receives it: what you are getting,
what state it is in, what to do first, and what comes from other people.

- [What is handed over](#what-is-handed-over)
- [What is not](#what-is-not)
- [State at handover](#state-at-handover)
- [First steps for the new owner](#first-steps-for-the-new-owner)
- [Third-party components and licenses](#third-party-components-and-licenses)
- [Differences from the original plan](#differences-from-the-original-plan)
- [Known limits](#known-limits)
- [Where to read more](#where-to-read-more)

## What is handed over

This repository, whole, under [GPL-2.0-or-later](LICENSE). It holds everything needed to
build, test, deploy and run the product, and nothing else exists outside it.

| Part | Where | What it is |
| --- | --- | --- |
| The WordPress plugin | `plugin/cobro-inmediato/` | PHP 8.2+, WooCommerce 9+. `make plugin-dist` builds the installable copy |
| The backend | `backend/` | Eight Python 3.13 Lambda functions, the Pey client, the operator's command for onboarding codes |
| The AWS deployment | `infra/` | An AWS CDK app in Python: the backend stack and a demo store stack |
| The local store | `docker/` | WordPress, WooCommerce and the backend on a laptop, with a fake Pey |
| The browser tests | `e2e/` | Playwright, against the local store |
| The documentation | `docs/`, `README.md`, this page | Listed [at the end](#where-to-read-more) |
| The build | `Makefile`, `.github/workflows/ci.yml` | One entry point for every task, and the checks every change passes |
| Instructions for AI coding agents | `CLAUDE.md`, `.claude/rules/` | The project's rules, as given to the agent that helped write it. Useful to a person too: they are the short form of this documentation |

The bounty's requirements, and where each is met:

| Requirement | Met by |
| --- | --- |
| The whole project deploys with AWS CDK | `infra/`: `make deploy` is `cdk deploy --all` |
| APIs are API Gateway and Lambda, in Python | `backend/src/cobro_inmediato/handlers/`, behind one HTTP API |
| Data lives in DynamoDB | One table, described in [docs/architecture.md](docs/architecture.md#the-data) |
| Every Pey call and every Pey webhook goes through the backend | The plugin has no Pey client and holds no Pey credential ([docs/security.md](docs/security.md)) |
| Each store charges into its own Pey account | The backend is multi-tenant: a store's charges are made with that store's API key |
| No "pey" or "CoDi" in the product's name | Product "Cobro Inmediato for WooCommerce", slug and text domain `cobro-inmediato` |

## What is not

- **No AWS account, domain or running service.** The stacks deploy into whatever account
  your credentials point at. Nothing of ours has to be migrated.
- **No Pey account and no Pey credential.** None was ever in the repository, in CI or in
  a deployment's configuration. Each store brings its own.
- **No secret of any kind.** CI needs none. The repository is public, and its whole
  history is scanned for secrets on every pull request.
- **No listing on WordPress.org.** The plugin passes WordPress's Plugin Check, and has not
  been submitted.
- **No merchants and no data.**

The terms of the bounty govern the transfer of rights. Nothing here adds to them or
limits them. The plugin's header and its `readme.txt` name DEV1 Softworks as author and
contributor, and so do `composer.json`, the headers of the translation files and the
`i18n` target of the `Makefile`; change them when the plugin is published under another
name.

## State at handover

Written on 2026-12-05, for release 0.1.0 (the tag `v0.1.0` on `master`). That release was
made with the two points marked "not yet" still open. **Update this section when they are
done.**

| What | State |
| --- | --- |
| Backend: unit and contract tests, `mypy --strict`, ruff | Passing in CI |
| Plugin: PHPUnit, PHPCS (WordPress), PHPStan level 8, Plugin Check, PHP 8.2 and 8.5 | Passing in CI |
| CDK app: template tests, `cdk synth` | Passing in CI |
| Local store from scratch, smoke test | Passing in CI |
| Browser tests: checkout, QR, request to a phone, duplicate webhook, second payment, wrong amount, lost webhook, expiry, connection wizard | Passing in CI, against the fake Pey |
| Demo store provisioning, rehearsed in an Amazon Linux container on arm64 | Passing in CI |
| **A deployment to AWS** | **Not yet.** The stacks have been synthesized and tested as templates, never deployed. Expect to fix something on the first attempt; [docs/deployment.md](docs/deployment.md#when-the-demo-store-fails-to-deploy) says how to keep the evidence |
| **A real payment through Pey** | **Not yet.** Everything that talks to Pey was written from Pey's documentation and tested against a fake built from its OpenAPI document. Nobody has yet paid a real charge created by this code |
| A review by someone who did not write it | Not done |

The second "not yet" is the one that matters most. Pey has no test environment, its
events have no published schema, and its documentation is silent or ambiguous in places
([docs/known-gaps.md](docs/known-gaps.md)). Each of those was modelled defensively, and
the first real payment is what tells whether the guesses were right. It costs one peso:
[docs/deployment.md](docs/deployment.md#connecting-the-demo-store).

## First steps for the new owner

1. **Deploy it:** [docs/deployment.md](docs/deployment.md). Three commands, about twenty
   minutes.
2. **Do what the runbook asks once:** subscribe to the alarms, check CloudTrail, name who
   may break glass ([docs/operations-runbook.md](docs/operations-runbook.md#once-after-the-first-deployment)).
3. **Connect the demo store and pay the $1 product.** Then deliver the same payment's
   webhook again from Pey's portal, if it allows it, and check the order changed once.
4. **Answer the open questions about Pey's API.** You are the one party who can:
   [docs/known-gaps.md](docs/known-gaps.md) lists them, with what the code assumes
   meanwhile and where. Each answer removes a guess.
5. **Take over the repository:** protect `master` and `develop` (neither is protected
   now), turn on GitHub's private vulnerability reporting (it is off), and decide where
   security reports should go ([docs/security.md](docs/security.md#reporting-a-vulnerability)).
6. **Keep onboarding codes as the secret they are.** A code issued for an existing store
   (`--store-id`) is the one thing that changes that store's Pey API key, and so where
   its buyers' money goes
   ([docs/security.md](docs/security.md#what-each-secret-is-worth-to-a-thief)). Decide
   who may issue them and how they reach a merchant.
7. **Before publishing the plugin:** set `Author` in `cobro-inmediato.php` and
   `Contributors` in `readme.txt`, and have a native speaker read the Mexican Spanish
   translation, which so far only its author has read.

## Third-party components and licenses

The project's own code is GPL-2.0-or-later. What follows is what someone else wrote:
everything that is shipped or deployed, and the tools the project names in its manifests.
What those tools bring with them is in the lock files, which also hold every version. A
test fails when the list of what goes into the Lambda functions falls behind its lock
file.

### Shipped inside the plugin

This is all a WordPress site receives when it installs the plugin.

| Component | License | Where | Use |
| --- | --- | --- | --- |
| QR Code Generator for JavaScript 2.0.4, by Kazuhiko Arase | MIT | `assets/lib/qrcode-generator/`, unmodified, with its checksum and license text | Draws the QR code in the buyer's browser |

The plugin has no Composer dependency at run time. "QR Code" is a registered trademark of
DENSO WAVE INCORPORATED.

### Packaged into the Lambda functions

Installed from `backend/uv.lock` when the CDK app builds the functions. Nothing is copied
into the repository.

| Package | License | Use |
| --- | --- | --- |
| aws-lambda-powertools | MIT-0 | Logging, the HTTP event handler |
| boto3, botocore, s3transfer | Apache-2.0 | AWS SDK: DynamoDB, KMS, SQS |
| httpx, httpcore | BSD-3-Clause | HTTP client, for Pey and for the stores |
| standardwebhooks | MIT | Signing and verifying, as Standard Webhooks specifies |
| anyio | MIT | Required by httpx |
| h11 | MIT | Required by httpcore |
| certifi | MPL-2.0 | Certificate authorities, for httpx |
| idna | BSD-3-Clause | Required by httpx |
| jmespath | MIT | Required by botocore |
| python-dateutil | Apache-2.0 or BSD-3-Clause | Required by botocore |
| six | MIT | Required by python-dateutil |
| urllib3 | MIT | Required by botocore |
| typing-extensions | PSF-2.0 | Required by several of the above |

A note on Apache-2.0 next to the GPL: the Free Software Foundation holds the Apache
License 2.0 compatible with version 3 of the GPL and not with version 2. This project is
licensed under version 2 **or any later version**, so the functions together with the AWS
SDK can be distributed under version 3. Running them as a service distributes nothing.
This is a description, not legal advice.

### Fetched when a store is built

Neither store is part of the product: the local one is for development and the demo one
for showing it. Their software is downloaded when they are built and is not
redistributed by this repository.

| Component | License | Used by |
| --- | --- | --- |
| WordPress | GPL-2.0-or-later | Both stores (the official Docker image, which also carries PHP, Apache and Debian) |
| WooCommerce | GPL-3.0-or-later | Both stores |
| The Mexican Spanish language packs of WordPress and WooCommerce | The license of each | Both stores |
| WP-CLI | MIT | Both stores |
| MariaDB | GPL-2.0 | Both stores |
| Mailpit | MIT | Both stores |
| Docker Engine, Docker Compose | Apache-2.0 | Both stores |
| Amazon Linux 2023 | Various free software licenses | The demo store's instance |
| DynamoDB Local | Amazon's DynamoDB Local License Agreement (not open source) | The local stack only |
| local-kms | MIT | The local stack only |
| ElasticMQ | Apache-2.0 | The local stack only |
| The official Python image (Debian, CPython) | Various free software licenses | The local backend's container |
| uv | MIT or Apache-2.0 | The local backend's container, and every Python install |

### Development and test tools

Used to build and check the project. None of them is in the plugin or in the Lambda
functions. One piece is deployed: the demo store's stack uses a small custom resource of
`aws-cdk-lib` to look up CloudFront's address list.

| Tools | License |
| --- | --- |
| AWS CDK (`aws-cdk-lib`, `aws-cdk-aws-lambda-python-alpha`, `constructs`, the `aws-cdk` CLI) | Apache-2.0 |
| ruff, mypy, pytest, jsonschema, boto3-stubs | MIT |
| moto, types-jsonschema | Apache-2.0 |
| PHPUnit, PHP_CodeSniffer and their components | BSD-3-Clause (two small components are MIT) |
| PHPStan and its extension installer, phpstan-wordpress, WordPress Coding Standards and their Composer installer, the WordPress, WooCommerce and WP-CLI stubs | MIT |
| PHPCSExtra, PHPCSUtils | LGPL-3.0-or-later |
| PHP Parallel Lint | BSD-2-Clause |
| Playwright, TypeScript | Apache-2.0 |
| The Node.js type definitions (`@types/node`) | MIT |
| Chromium, downloaded by Playwright | BSD-3-Clause and others |
| gitleaks | MIT |
| ShellCheck | GPL-3.0 |
| WordPress Plugin Check | GPL-2.0-or-later |
| The GitHub Actions of `.github/workflows/ci.yml`, and AWS's build image for Lambda packages | The license of each |

### Pey's own material

- `backend/tests/contract/pey-openapi.json` is an unmodified copy of the OpenAPI document
  Pey publishes at `docs.pey.mx`, version `2026-10-20`. The contract tests are written
  against it. It is Pey's.
- "Pey" and "CoDi" appear in descriptions, as the bounty allows, and never in the name of
  the product, the plugin or its slug. CoDi is a registered trademark of Banco de México.
  The plugin says in its description that it is affiliated with neither.

## Differences from the original plan

The project followed a written brief. Where the result differs, it is on purpose, and for
these reasons.

**Decided by the project's owner:**

- **One order has one charge, for good.** The brief had a charge per attempt and a new
  charge when the buyer switched method. Pey cannot cancel what it creates, so every
  extra charge is one more thing a buyer can pay. Switching method adds an instrument to
  the same charge, and an expired charge is discarded: the buyer places a new order.
- **Whatever the buyer pays with lives six minutes,** Pey's minimum. There is no setting
  for it, because a QR can be paid more than once until it expires. A charge ends with
  its last instrument: after six minutes, or up to about 26 when the buyer keeps
  switching method.
- **Payment links are off unless the merchant turns them on.** A link never expires at
  Pey and can be paid by card.
- **A break-glass role** is how a person decrypts a credential. Nobody's everyday
  permissions can, an administrator's included; who may assume the role is set when
  deploying, and every use is announced. An administrator who rewrites the key's policy
  can still get in, on the record.

**Forced by Pey's API:**

- **The plugin works out the webhook URL before connecting.** Pey shows a webhook secret
  only after the URL is saved, so the onboarding code carries the store's id and one
  request connects the store with both credentials
  ([docs/store-api.md](docs/store-api.md)).
- **The sweeper asks Pey before it expires a charge,** instead of only marking it by the
  clock, and the same asking recovers lost webhooks. One exception: a charge Pey could not
  be asked about for 24 hours is expired anyway, and says so.

**Chosen while building:**

- **The plugin has no runtime dependency.** The brief had the Standard Webhooks PHP
  library, prefixed with Strauss. The signature is two small classes instead, held to the
  same test vectors as the backend's, so there is nothing to prefix or to keep patched.
- **The plugin confirms a notification by asking the backend,** and remembers what it
  applied on the order itself instead of in a table of ids with an expiry.
- **The QR comes first for every buyer.** The brief had the request to a phone as the
  default on mobile. A buyer chooses on the payment page.
- **WooCommerce's "Hold stock" is handled in code** instead of by a warning in the
  settings: the plugin keeps WooCommerce's timer away from an order whose charge can
  still be paid. The documentation still asks for 30 minutes or more, for the stock.
- **The plugin's unit tests need no WordPress.** They run against small fakes; WordPress
  itself is exercised by the smoke test and the browser tests.
- **A real payment from a laptop reads no key from a file.** In `make real-mode` the
  merchant's key is typed into the plugin, as in production.
- **The demo store is provisioned through Systems Manager, not user data,** so a new
  version of the plugin does not replace the instance. It is connected to the backend by
  hand, so no Pey credential and no onboarding code passes through CloudFormation.
- **Two routes were added:** `GET /v1/stores/{store_id}`, for the plugin to test its
  connection, and `PUT /v1/stores/{store_id}/pey-webhook-secret`, for a webhook secret
  rotated in Pey. A store's Pey API key changes only by connecting again.

**Owed:**

- **More metrics, and tracing.** The functions publish two metrics, both about Pey
  (attempts and failures, behind the alarm on Pey), and no X-Ray trace. Nothing measures
  how long Pey takes, or counts charges and payments.
- **Rotating a store's secrets from the plugin.** The route exists
  (`POST /v1/stores/{store_id}/rotate-secret`); the plugin has no button for it. Until it
  does, a store gets new secrets by connecting again.

## Known limits

- **Changing a store's Pey API key takes the operator.** The merchant asks for an
  onboarding code and connects again; nothing in WordPress is enough
  ([docs/security.md](docs/security.md#what-each-secret-is-worth-to-a-thief)).
- **Anyone on a payment page can have a CoDi request sent to any phone number.**
- **A second payment whose webhook is lost is not seen.** The backend stops asking Pey
  about a charge once it is closed.
- **No refunds.** Pey has no refund API. An extra or late payment is reported to the
  merchant, who refunds in Pey.
- **Replacing a Pey API key strands the charges that are open:** Pey answers a key about
  its own transactions only.
- **The API's rate limit is shared** by all stores.
- **There is no tool to list, stop or delete a store,** only commands by hand
  ([docs/operations-runbook.md](docs/operations-runbook.md#stores)).
- **Restoring the table has not been rehearsed.**
- **Not covered by the browser tests:** payment links, the classic checkout, a store
  without HPOS.
- **MXN only,** which the plugin checks, and at most $1,000,000 a charge: Pey documents
  that limit for requests to a phone, and the code applies it to every method.
- **The demo store is a demo:** one instance, no backups.

## Where to read more

| Page | For |
| --- | --- |
| [README.md](README.md) | Trying it in five minutes |
| [docs/architecture.md](docs/architecture.md) | How the parts fit, and why |
| [docs/deployment.md](docs/deployment.md) | Deploying to AWS, the demo store, costs |
| [docs/operations-runbook.md](docs/operations-runbook.md) | Running it: stores, secrets, alarms, dead letters |
| [docs/security.md](docs/security.md) | What is protected, how, and what is not |
| [docs/known-gaps.md](docs/known-gaps.md) | Where Pey's documentation is silent, and what the code assumes |
| [docs/plugin.md](docs/plugin.md) | The plugin, for merchants and developers |
| [docs/store-api.md](docs/store-api.md), [docs/charges.md](docs/charges.md), [docs/notifications.md](docs/notifications.md) | The API between a store and the backend |
| [docs/payment-confirmation.md](docs/payment-confirmation.md) | How a charge becomes paid or expired |
| [docs/credential-storage.md](docs/credential-storage.md) | The KMS key, its policy, breaking glass |
| [docs/local-development.md](docs/local-development.md) | The local store, simulated payments, browser tests |
