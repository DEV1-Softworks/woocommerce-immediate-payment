# Cobro Inmediato for WooCommerce

Instant CoDi payments for WooCommerce, powered by the Pey API. Not affiliated with Pey or
Banco de México.

A buyer pays a WooCommerce order from their banking app by scanning a QR code, accepting a
push notification, or opening a payment link, and the order is marked paid when the payment
is confirmed. Each store charges into its own Pey account.

> **Status:** in development for the Pey WordPress Bounty (Hackatón México 2026). The
> repository currently holds the project scaffold; features land one pull request at a time.

## How it is built

- `plugin/cobro-inmediato/`: the WordPress plugin (PHP 8.2+, WooCommerce 9+). It never calls
  Pey and never stores a Pey API key.
- `backend/`: Python 3.13 AWS Lambda functions behind API Gateway, with data in DynamoDB.
  Every call to Pey and every Pey webhook goes through here.
- `infra/`: the AWS CDK app (Python) that deploys everything.
- `docs/`: documentation, including [known gaps in the Pey API docs](docs/known-gaps.md).

## Development

You need GNU Make, [uv](https://docs.astral.sh/uv/), Node.js 22+, PHP 8.2+ and Composer.

```sh
make setup   # install every dependency from the lock files
make lint    # ruff, mypy, PHP lint, PHPCS (WordPress standard), PHPStan
make test    # pytest for the backend and the CDK app
make synth   # cdk synth
make help    # everything else
```

Branches: `master` is production and `develop` is integration. Work happens on
`feature/<name>` branches merged into `develop` through pull requests.

## License

[GPL-2.0-or-later](LICENSE).
