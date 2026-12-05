# Cobro Inmediato for WooCommerce

Instant CoDi payments for WooCommerce, powered by the Pey API. Not affiliated with Pey or
Banco de México.

A buyer pays a WooCommerce order from their banking app by scanning a QR code, accepting a
push notification, or opening a payment link, and the order is marked paid when the payment
is confirmed. Each store charges into its own Pey account.

> **Status:** version 0.1.0, built for the Pey WordPress Bounty (Hackatón México 2026).
> Everything runs and is tested against a fake Pey, locally and in CI. It has not yet been
> deployed to AWS, and no real payment has gone through it: [HANDOVER.md](HANDOVER.md)
> says exactly what was checked and what was not.

## Quick start

You need Docker and GNU Make. Nothing here touches the real Pey or real money.

```sh
make up     # a WooCommerce store at http://localhost:8080, connected to a local backend
```

The first run takes a few minutes and prints the store's administrator password once.
Then:

1. Open http://localhost:8080, put the $1 product in the cart and check out, choosing
   "Paga con CoDi" as the payment method. The payment page shows a QR code and a countdown.
2. Pay it, playing the buyer's bank. The order's number is on the page and in its address:

   ```sh
   make simulate-payment ORDER=<number>
   ```

3. The page moves on to "order received" within a few seconds, and the order is
   "processing" in the store's admin (http://localhost:8080/wp-admin).

On another order, `make simulate-payment ORDER=<number> WEBHOOKS=2` delivers Pey's
webhook twice, and the order still changes once. `make down` stops everything;
[Local store](#local-store) has the rest.

## Documentation

| If you want to | Read |
| --- | --- |
| Take the project over | [HANDOVER.md](HANDOVER.md): what it is, its state, first steps, third-party licenses |
| Understand how it works | [docs/architecture.md](docs/architecture.md) |
| Deploy it to AWS | [docs/deployment.md](docs/deployment.md) |
| Run it | [docs/operations-runbook.md](docs/operations-runbook.md): stores, secrets, alarms, dead-letter queues |
| Review its security | [docs/security.md](docs/security.md), [docs/credential-storage.md](docs/credential-storage.md) |
| Know what was assumed about Pey's API | [docs/known-gaps.md](docs/known-gaps.md) |
| Install or change the plugin | [docs/plugin.md](docs/plugin.md) |
| Work on the code | [docs/local-development.md](docs/local-development.md), and [Development](#development) below |
| Read the API between a store and the backend | [docs/store-api.md](docs/store-api.md), [docs/charges.md](docs/charges.md), [docs/notifications.md](docs/notifications.md), [docs/payment-confirmation.md](docs/payment-confirmation.md) |

## How it is built

```text
WooCommerce store ── signed requests ──► API Gateway ──► Lambda (Python) ──► Pey API
 + the plugin    ◄── signed notifications ──────────────────┘    ▲
                                    DynamoDB · KMS · SQS         └── Pey webhooks (signed)
```

- `plugin/cobro-inmediato/`: the WordPress plugin (PHP 8.2+, WooCommerce 9+). It never calls
  Pey and never stores a Pey API key.
- `backend/`: Python 3.13 AWS Lambda functions behind API Gateway, with data in DynamoDB.
  Every call to Pey and every Pey webhook goes through here.
- `infra/`: the AWS CDK app (Python) that deploys everything: the backend, and a demo store
  on one EC2 instance behind CloudFront.
- `docker/`: the local store used for development.
- `e2e/`: browser tests (Playwright) of the local store.
- `docs/`: the pages listed above.

## Local store

With Docker running, one command gives you a WooCommerce store with the plugin installed:

```sh
make up
```

It serves the store at http://localhost:8080 in Mexican Spanish, with prices in MXN and three
sample products ($1, $50 and $500). The plugin directory is mounted into the container, so
edits to the PHP files apply on the next page load. Every email the store sends is caught by
Mailpit at http://localhost:8025, and WordPress's scheduled events are run once a minute by
the `cron` service.

The same command starts a local copy of the backend at http://localhost:8787: the Lambda
handlers behind a small HTTP adapter that feeds them API Gateway events, with DynamoDB Local
for storage, a local KMS for encrypting store credentials and a local SQS whose queues the
adapter polls for the functions that consume them. It also runs the scheduled function on
its clock. After editing backend code, run `make restart-backend`.

`make up` also connects the store to that backend, the way a real store connects: an
onboarding code and `wp cobro-inmediato connect`. The backend answers Pey's calls from an
in-process fake, so no real money moves. To pay an order, place it in the store with CoDi
and run `make simulate-payment ORDER=<number>`: the fake Pey takes the payment and sends
its webhook, and the backend and the plugin do the rest as they would in production.
[docs/local-development.md](docs/local-development.md) has the details, the browser tests
and how to take one real payment from the local store.

The first `make up` generates the administrator password and prints it once; save it then.
Later runs change nothing and print no password.

```sh
make smoke                    # check the running store and backend are set up as expected
make simulate-payment ORDER=7 # pay order 7 at the fake Pey (WEBHOOKS=2, AMOUNT=1.00, ...)
make e2e                      # browser tests against the running store (after make setup-e2e)
make real-mode                # talk to the real Pey: real money; make fake-mode goes back
make onboarding-code          # issue a code that connects a store to the local backend
make connect-store            # connect the local store again, if it lost its connection
make wp CMD="plugin list"     # run any WP-CLI command in the store
make down                     # stop the store, keep its data
make reset                    # stop it and delete its data
```

Ports, the WooCommerce version and the admin account can be changed in `docker/.env`; see
[docker/.env.example](docker/.env.example).

## Deploying to AWS

With Docker running and AWS credentials in your shell:

```sh
make setup-infra     # the CDK app's dependencies
make cdk-bootstrap   # once for each AWS account and region
make deploy          # the backend and the demo store; prints what to do next
```

The stacks name no account and no region, so they deploy wherever your credentials point.
The demo store comes up as an unconnected WooCommerce store at an https address of
CloudFront's: connecting it takes an onboarding code and a Pey account, like any store,
and from then on its payments are real. `make destroy` deletes the stacks and keeps the
backend's table and encryption key. [docs/deployment.md](docs/deployment.md) covers the
options, the costs (about 20 USD a month for both stacks) and how to operate the store.

## Development

You need GNU Make, Docker, [uv](https://docs.astral.sh/uv/), Node.js 22+, PHP 8.2+ and
Composer.

```sh
make setup   # install every dependency from the lock files
make lint    # ruff, mypy, PHP lint, PHPCS (WordPress standard), PHPStan, shellcheck, tsc
make test    # pytest for the backend and the CDK app, PHPUnit for the plugin
make e2e     # Playwright against the running local store (make up first)
make synth   # cdk synth; builds the Lambda packages in Docker (arm64, emulated on x86)
make rehearse-demo-store  # provision the demo store in an Amazon Linux container, no AWS
make i18n    # update the plugin's translation files after changing a text
make help    # everything else
```

Branches: `master` is production and `develop` is integration. Work happens on
`feature/<name>` branches merged into `develop` through pull requests. A release is a
`release/x.y.z` branch merged into `master`, tagged `vX.Y.Z` there and merged back into
`develop`; the plugin's version is in its header, in `COBRO_INMEDIATO_VERSION` and in
`Stable tag` of its `readme.txt`.

## License

[GPL-2.0-or-later](LICENSE).
