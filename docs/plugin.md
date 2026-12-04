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
| Order meta `_cobro_inmediato_noted` | The ids of the notifications already written as a note on the order (the last 50) |
| WP-Cron event `cobro_inmediato_reconcile` | The check of unpaid orders, every five minutes |

`store_secret` signs the store's requests and `notify_secret` verifies the backend's
notifications. Neither is a Pey credential. To keep them out of the database, define all
four values in `wp-config.php` instead; a constant wins over the option:

```php
define( 'COBRO_INMEDIATO_BACKEND_URL', 'https://<api>' );
define( 'COBRO_INMEDIATO_STORE_ID', 'st_…' );
define( 'COBRO_INMEDIATO_STORE_SECRET', 'whsec_…' );
define( 'COBRO_INMEDIATO_NOTIFY_SECRET', 'whsec_…' );
```

Deactivating the plugin takes the event off the schedule. Deleting it removes the event and
both options. Orders keep their meta: it is part of the store's sales records.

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

After a pending or failed charge the buyer lands on the payment page, described below.

`order_conflict` happens when WooCommerce submits a pending order again after the buyer
changed the cart. The order has a charge for the old total and a charge is never replaced,
so the plugin reads that charge: if it is over, the order ends with it and the next attempt
creates a new order; if it is still open, the buyer is told.

Nothing about a failure is shown to the buyer beyond those messages. The backend's error
code and HTTP status go to the WooCommerce log, under the source `cobro-inmediato`.

## The payment page

WooCommerce's own order-pay page (`/checkout/order-pay/<id>/?key=<order key>`), where the
plugin adds the order's total and a frame that a script fills in:

- **QR code.** The code is drawn in the buyer's browser from the text Pey returned, with
  error correction M. Its content goes to no third party: the library that draws it
  (`qrcode-generator`, MIT) ships inside the plugin, in `assets/lib/`.
- **Request to my phone.** The buyer types the ten-digit number registered with CoDi and
  gets the request in their banking app. The store sends the number to the backend and
  keeps it nowhere; the page shows its last four digits. The form starts with the order's
  billing phone only for the logged-in customer who owns the order.
- **Payment link.** Offered only when the merchant turned it on. It opens Pey's page in a
  new tab and comes back to the order.
- **Countdown.** The time left on what is on screen, counted from the store's clock, not
  the buyer's.

The page asks the store every three seconds, and stops while its tab is hidden. When the
charge is paid it thanks the buyer and goes to the order-received page; when it expired it
says that nothing was charged and links back to the checkout; when a payment of another
amount arrived it says the store will be in touch.

Switching follows the backend's rules ([charges.md](charges.md)): going back to a QR the
buyer already had shows the same code, a second request to another phone waits until the
first one cannot be accepted any more, and a charge has five instruments at most. The page
has a sentence for each of those refusals.

### The routes behind it

The browser never talks to the backend. The script asks two routes of the store, and the
store asks the backend with its signature:

| Route | Does |
| --- | --- |
| `GET /wp-json/cobro-inmediato/v1/orders/<id>/charge?key=<order key>` | The charge as it stands. Applies a final status to the order |
| `POST /wp-json/cobro-inmediato/v1/orders/<id>/method` with `key`, `method`, `phone` | Pays the same charge another way, or tries again after a failure |

- The credential is the order key, compared in constant time, as on WooCommerce's own
  order-pay page. A wrong key, an order that does not exist and an order paid with another
  gateway all get the same `404`, before the backend is asked anything.
- The answer holds what the page draws and nothing else: status, method, seconds left, and
  the QR text, the link or the last four digits of the phone while they can be paid. No
  charge id, no order key hash, no transaction id.
- An order that no longer awaits payment gets nothing new to pay with: choosing a method
  for it only shows its charge as it stands.
- A refusal the buyer can act on reaches the page by its code (`push_pending`,
  `too_many_attempts`, `charge_in_progress`, `charge_changed`). Anything else is logged
  for the merchant with the backend's error code and status, and the buyer is asked to
  wait. Nothing is retried towards the backend.
- Every answer is sent with `Cache-Control: no-store`.

What the script needs (the two addresses, the order key, the texts in the site's language)
is printed in a `data-config` attribute of the frame. The page uses no inline script and
builds everything it shows as text nodes, never as HTML.

## What a final charge does to an order

| Charge | Order awaiting payment (`pending`, `failed`) | Any other order |
| --- | --- | --- |
| `paid` | `payment_complete()` with Pey's transaction id | A note, no change |
| `expired` | Cancelled | A note, no change |
| `amount_mismatch` | On hold, with the transaction id | A note, no change |

Each final status is applied once per order. An expired charge is never reopened: the buyer
places a new order.

The payment page of two tabs, and later the backend's notification, can all learn that a
charge was paid within the same second. `OrderCharges::apply()` therefore closes an order
under a lock of that order (a MySQL named lock, `GET_LOCK`), reads the order's meta again
from the database once it holds it, and writes "applied" in the same save as the order's
new status. A request that cannot get the lock within five seconds changes nothing: the
one holding it finishes the job. On a database without named locks the lock is skipped
and the "applied" mark alone decides.

## How an order learns of its payment

Three ways, and none depends on another. All of them end in the same place: the store reads
the charge from the backend with its own signed request, and `OrderCharges::apply()` moves
the order by that answer, once.

| How | When |
| --- | --- |
| The payment page | Every three seconds while the buyer has it open |
| The backend's notification | Seconds after Pey confirms the payment, or after the charge expires |
| The scheduled check | Every five minutes, for every order still awaiting payment |

The buyer coming back to the order-received page of an order that still awaits payment, as
after paying through a payment link, also asks once before the page is shown.

### Notifications

The backend posts to `/?rest_route=/cobro-inmediato/v1/notify`
([notifications.md](notifications.md)). The route is public; its credential is the
signature.

1. **Verified, then read.** The signature is checked over the raw body with `notify_secret`,
   and the timestamp must be within five minutes. Nothing decodes the body before that:
   the request is taken at `rest_pre_dispatch`, ahead of WordPress's own reading of a JSON
   body. Anything not verified gets a `401`, whatever it contains.
2. **Matched.** The order must be one of this gateway, hold the charge the notification
   names, and have an order key with the hash it names. Otherwise the answer is `200` and
   nothing happens.
3. **Confirmed.** The store reads the charge from the backend. The order moves by that
   answer, never by the notification: a leaked `notify_secret` cannot mark an order as
   paid. If the backend cannot be reached the answer is `503` and the backend delivers
   again later.
4. **Once.** The same notification any number of times changes the order once.

`charge.extra_payment` (a second payment of a QR, or a payment after expiry) adds a note
for the merchant with Pey's transaction id and the amount, once per payment, and never
changes the order's status. The money is in the merchant's Pey account, and a refund is
theirs to make there.

### The scheduled check

`cobro_inmediato_reconcile` runs every five minutes on WP-Cron. It takes the fifty oldest
orders of this gateway that are `pending` or `failed`, reads each one's charge, and stops
early when the backend cannot be reached or after twenty seconds. A store that received no
notification at all still completes a paid order within about five minutes.

WP-Cron only runs when the site has visitors. On a store with little traffic, run it from
the system's cron, which is what the local stack does:

```sh
*/1 * * * * wp --path=/var/www/html cron event run --due-now --quiet
```

### WooCommerce's "Hold stock" setting

WooCommerce cancels unpaid orders after the minutes set in WooCommerce > Settings >
Products > Inventory > Hold stock (60 by default). It knows nothing of the charge, so the
plugin keeps it away from an order whose charge can still be paid, and for thirty minutes
after that charge ran out: the charge's own expiry cancels the order. A charge can live up
to 26 minutes when the buyer keeps switching method. With "Hold stock" below 30 the stock
reserved at checkout is released before the charge ends, and the last unit can be sold
twice: keep it at 30 or more.

Stock itself is WooCommerce's: it is reduced when a payment completes the order or puts it
on hold, and an order cancelled by an expired charge never had its stock reduced.

## Settings

WooCommerce > Settings > Payments > Cobro Inmediato: enable the method, its title and
description at checkout, and the payment link switch. Payment links are off by default,
because a link can be paid by card if the Pey account accepts cards, and it never expires at
Pey, so it can still be paid after its order was cancelled.

## Not built yet

- The connection wizard, the order meta box and the Spanish translation. The payment page's
  texts and the order notes are in English until then.
- Simulating a payment on the local stack. Until then a local order is paid by hand, with
  the backend's own code.

## Development

```sh
make setup-plugin   # Composer dependencies, all development-only
make lint-plugin    # PHP lint, PHPCS (WordPress standard), PHPStan level 8
make test-plugin    # PHPUnit; needs no WordPress
```

The unit tests replace WordPress with a few fakes (`tests/fakes/`). They cover the request
signature against the vector the backend's tests use, the client, the connection, what a
charge does to an order, the order's lock, the payment page's routes, the verification of a
notification against the vector the backend's tests send, the receiver and the scheduled
check. `make up` connects the local store to the local backend against the fake Pey, and
`make smoke` then places an order through the real gateway, loads its payment page, asks
its routes with and without the order key, and sends the receiver an unsigned, a signed and
a replayed notification. The local stack runs WP-Cron from its `cron` service once a
minute, because WordPress cannot reach its own address from inside its container.

A third-party script goes in `assets/lib/<name>/`, unmodified, with a `README.md` that says
where it came from, its version, its checksum and its license. Not in a folder named
`vendor`: `.distignore` leaves those out of the installable plugin.
