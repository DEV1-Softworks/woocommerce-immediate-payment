# The plugin

What the WordPress plugin does and where it keeps things. For whoever installs it on a
store, and for whoever writes or reviews its code. The requests it sends are specified in
[store-api.md](store-api.md) and [charges.md](charges.md).

The plugin talks to one service only: its Cobro Inmediato backend, server to server. It never
calls Pey, and the buyer's browser never sees the backend.

## Connecting a store

The connection wizard in the settings page comes in a later release. Until then a store is
connected from the command line, which is also how an operator automates it:

```sh
printf '%s\n%s\n' "$PEY_API_KEY" "$PEY_WEBHOOK_SECRET" |
  wp cobro-inmediato connect --backend-url=https://<api> --code=<onboarding code>
```

The steps before that command are in [store-api.md](store-api.md): get an onboarding code
from the backend's operator, save the webhook URL in the Pey portal, and copy the secret Pey
reveals. The webhook URL is `<backend URL>/v1/pey/webhooks/<store id>`, and the store id is
the part of the code before the dot.

- The Pey API key and the Pey webhook secret are read from standard input, so they stay out
  of the process list and the shell history. They are sent to the backend once and are
  **never stored in WordPress**.
- `--site-url` says where the backend reaches the store. It defaults to the home URL.
- The backend URL must be `https` with nothing after the host. Plain `http` is accepted only
  when `WP_ENVIRONMENT_TYPE` is `local` or `development`.

| Command | Does |
| --- | --- |
| `wp cobro-inmediato connect` | Connects the store and keeps the two secrets the backend issues |
| `wp cobro-inmediato status` | Asks the backend for this store, with a signed request |
| `wp cobro-inmediato disconnect` | Forgets the connection kept in this site |

## What is stored

| Where | Holds |
| --- | --- |
| Option `cobro_inmediato_connection` (not autoloaded) | Backend URL, store id, `store_secret`, `notify_secret`, when it connected |
| Option `woocommerce_cobro_inmediato_settings` | Enabled, title, description, whether payment links are offered |
| Order meta `_cobro_inmediato_charge_id` | The backend's id of the order's charge |
| Order meta `_cobro_inmediato_charge_status`, `_cobro_inmediato_expires_at` | The charge as last seen |
| Order meta `_cobro_inmediato_applied_status` | The final status already applied to the order |

`store_secret` signs the store's requests and `notify_secret` verifies the backend's
notifications. Neither is a Pey credential. To keep them out of the database, define all
four values in `wp-config.php` instead; a constant wins over the option:

```php
define( 'COBRO_INMEDIATO_BACKEND_URL', 'https://<api>' );
define( 'COBRO_INMEDIATO_STORE_ID', 'st_…' );
define( 'COBRO_INMEDIATO_STORE_SECRET', 'whsec_…' );
define( 'COBRO_INMEDIATO_NOTIFY_SECRET', 'whsec_…' );
```

Deleting the plugin removes both options. Orders keep their meta: it is part of the store's
sales records.

## At checkout

The payment method is offered when it is enabled, the store is connected, the currency is
MXN and the total is at most $1,000,000 (Pey's limit for one charge). It works with the
classic checkout and with the Cart and Checkout blocks, and with HPOS.

Placing the order:

1. The plugin asks the backend for the order's charge (`POST /v1/charges`) with the order
   id, a SHA-256 of the order key, the total as text with two decimals and a concept
   (`Order 1001`; filter `cobro_inmediato_charge_concept`). The first instrument is a QR.
2. It stores the charge id on the order and sends the buyer to the order's payment page.

One order has one charge. Submitting the same order again returns the same charge, so a
double click, a second tab or a retry after a timeout cannot charge twice.

| The backend answers | The buyer sees | The order |
| --- | --- | --- |
| A pending or failed charge | The order's payment page | Stays pending |
| A charge already paid | The order-received page | Paid |
| A charge that expired | "The time to pay ran out… place your order again" | Cancelled |
| A payment of another amount | "The store is reviewing it and will contact you" | On hold |
| `order_conflict` | "This order already has a payment in progress for a different total…" | Unchanged |
| An error, or no answer | "Try again in a moment" or "not available right now" | Unchanged |

`order_conflict` happens when WooCommerce submits a pending order again after the buyer
changed the cart. The order has a charge for the old total and a charge is never replaced,
so the plugin reads that charge: if it is over, the order ends with it and the next attempt
creates a new order; if it is still open, the buyer is told.

Nothing about a failure is shown to the buyer beyond those messages. The backend's error
code and HTTP status go to the WooCommerce log, under the source `cobro-inmediato`.

## What a final charge does to an order

| Charge | Order awaiting payment (`pending`, `failed`) | Any other order |
| --- | --- | --- |
| `paid` | `payment_complete()` with Pey's transaction id | A note, no change |
| `expired` | Cancelled | A note, no change |
| `amount_mismatch` | On hold, with the transaction id | A note, no change |

Each final status is applied once per order. An expired charge is never reopened: the buyer
places a new order.

## Settings

WooCommerce > Settings > Payments > Cobro Inmediato: enable the method, its title and
description at checkout, and the payment link switch. Payment links are off by default,
because a link can be paid by card if the Pey account accepts cards, and it never expires at
Pey, so it can still be paid after its order was cancelled.

## Not built yet

- The payment page itself: the QR, the countdown, the push request and the method switcher.
  Until then the order's payment page shows WooCommerce's order summary only.
- Receiving the backend's notifications ([notifications.md](notifications.md)) and the
  scheduled reconciler. Until then an order moves only when its buyer submits it again.
- The connection wizard, the order meta box and the Spanish translation.

## Development

```sh
make setup-plugin   # Composer dependencies, all development-only
make lint-plugin    # PHP lint, PHPCS (WordPress standard), PHPStan level 8
make test-plugin    # PHPUnit; needs no WordPress
```

The unit tests replace WordPress with a few fakes (`tests/fakes/`). They cover the request
signature against the vector the backend's tests use, the client, the connection and what a
charge does to an order. `make up` connects the local store to the local backend against
the fake Pey, and `make smoke` then places an order through the real gateway.
