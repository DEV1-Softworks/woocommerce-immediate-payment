# Charges

How a store asks the backend to collect an order, and what keeps one order from being
charged twice. For whoever writes or reviews the plugin, and for whoever operates the
backend. Every route here is signed by the store, as [store-api.md](store-api.md) describes.

## The rules

1. **One order, one charge.** Asking for the charge of an order that already has one returns
   that charge. A charge is never replaced by another.
2. **Pey is asked for each instrument once.** The backend records that it is about to call
   Pey before it calls, and records the answer afterwards. A request that finds the record
   already there does not call Pey. An answer that never arrives is never asked for again.
3. **An expired charge is discarded.** It is not reopened or extended after the fact. The
   order is cancelled and the buyer starts over with a new order.
4. **A charge is paid once.** Whatever arrives after that is recorded and reported to the
   merchant, never applied to an order.

Pey has no idempotency keys, cannot cancel a QR, a push request or a payment link, and has
no refund API. Rules 1 and 2 are therefore enforced here, with DynamoDB conditional writes,
and [what Pey allows anyway](#what-pey-allows-anyway) lists the cases no code of ours can
close.

## Charges and instruments

A **charge** is what the buyer owes for one order: an amount and a status. An **instrument**
is one thing the buyer can pay it with: a CoDi QR, a push request sent to a phone, or a
payment link. A charge starts with one instrument and gets another when the buyer switches
method. A payment through any of them pays the same charge.

| Status | Meaning | The plugin's part |
| --- | --- | --- |
| `pending` | Waiting for a payment | Show the current instrument |
| `failed` | No instrument could be created yet | Let the buyer try a method again |
| `paid` | Confirmed with Pey | Complete the order |
| `expired` | Time ran out with no payment | Cancel the order; the buyer starts over |
| `amount_mismatch` | A payment arrived for another amount | Put the order on hold for the merchant |

`pending` and `failed` are open: the charge can still get an instrument or a payment. The
other three are final. This API only creates charges and instruments. The final statuses
are set by the code that asks Pey whether a charge was paid, on Pey's webhooks and every
minute ([payment-confirmation.md](payment-confirmation.md)), and the store hears of each
one ([notifications.md](notifications.md)). A charge is marked `expired` about a minute and
a half after its time ran out, once Pey has been asked and shows no payment; in between it
is still `pending`, shows nothing to pay with and takes no new method.

Every instrument lives 360 seconds, Pey's minimum. A QR can be paid more than once until it
expires, so the shortest life is the smallest window for a second payment. A charge expires
with its last instrument.

## Endpoints

All under `/v1`. Bodies are JSON objects of at most 8 KiB with exactly the fields listed.

### `POST /charges`

The charge of an order, created if the order has none.

```json
{
  "order_id": "1001",
  "order_key_hash": "<sha-256 of the WooCommerce order key, hexadecimal>",
  "amount": "150.00",
  "concept": "Pedido 1001",
  "method": "qr"
}
```

- `amount` is text with exactly two decimals, above zero and at most `1000000.00`. It is
  never a JSON number: an amount must not pass through a float.
- `concept` is reduced to what a bank statement can show: accents stripped, 40 characters.
- `method` is `qr`, `push` or `link`. `push` needs `phone` (ten digits). `link` needs
  `success_url` and `back_url`, both `https` addresses of the store itself.

`201` when the charge was created, `200` when the order already had it:

```json
{
  "charge_id": "ch_2f1c9a7e5b3d4c6f8a0b1c2d3e4f5a6b",
  "order_id": "1001",
  "order_key_hash": "…",
  "status": "pending",
  "amount": "150.00",
  "expires_at": "2026-12-04T18:06:00+00:00",
  "method": "qr",
  "payable_until": "2026-12-04T18:06:00+00:00",
  "qr_string": "…"
}
```

What the buyer pays with depends on `method`: `qr_string` (render it client-side, error
correction M), `payment_link_url`, or `push_sent: true` with `phone_last4`. It is present
only while the charge is `pending` and that instrument can still be paid, together with
`payable_until`, the time a countdown should show. `expires_at` is when the charge itself
is given up, which is later when the buyer went back to an instrument they already had:
the charge lives as long as the last instrument created for it. A final charge
carries `closed_at` instead, and `transaction_id` (Pey's id of the payment that closed it)
when it is `paid` or `amount_mismatch`.

When Pey did not create the instrument the answer is still the charge, with
`"status": "failed"`, `"method": null` and a `failure`:

```json
{ "failure": { "method": "qr", "code": "pey_rate_limited" } }
```

Asking again for the same order does not retry: it returns the same failed charge. The buyer
tries again with `switch-method`.

A repeated request must carry the same `amount` and `order_key_hash`; otherwise it is a
`409 order_conflict`. Its `method` is ignored: the charge is returned as it stands.

### `GET /charges/{charge_id}`

The charge as it stands, in the same shape. Another store's charge is a `404`, exactly like
one that does not exist.

### `POST /charges/{charge_id}/switch-method`

Pay the same charge another way, or try again after a failure. The body is `method` with
the fields that method needs. `200` with the charge.

- Going back to a method the buyer already has an instrument for reuses it and does not call
  Pey: a QR with at least a minute left, a push to the same phone, and a payment link always
  (Pey never expires a link, so a second one would be a second thing to pay).
- Otherwise a new instrument is created and the charge now expires with it.
- If Pey does not create it, the charge keeps the instrument it had and the answer carries a
  `failure` for the method that was tried.

### Errors

| Status | `code` | Meaning |
| --- | --- | --- |
| 400 | `invalid_request` | A field is missing, unknown or of the wrong shape |
| 404 | `charge_not_found` | No such charge for this store |
| 409 | `order_conflict` | The order has a charge for another amount or order key |
| 409 | `charge_in_progress` | Another request is at Pey for this charge. Ask again after `Retry-After` |
| 409 | `charge_changed` | The charge changed while this request ran. Read it again |
| 409 | `charge_closed` | The charge is final, past its expiry, or older than 20 minutes |
| 409 | `push_pending` | A push request may still be on a phone. `Retry-After` says for how long |
| 409 | `too_many_attempts` | The charge has had its five instruments |
| 409 | `store_must_reconnect` | The store's Pey API key cannot be read |

Failure codes of an instrument: `pey_rejected` (Pey refused it, for instance a phone that
cannot receive CoDi requests), `pey_key_rejected` (the store's API key no longer works),
`pey_rate_limited`, `pey_unreachable` (nothing was sent), `not_sent` (the request was
unusable, a fault of ours), `pey_outcome_unknown` (Pey may or may not have created it) and
`abandoned` (the backend died while asking).

## How a charge is created exactly once

```text
1. read      ORDER#<store>#<order>          has the order a charge?   yes -> return it
2. write     ORDER# + CHARGE#, if absent    one transaction           lost -> return the winner's
3. call      Pey, one POST                  never retried
4. write     the outcome, if unchanged      conditional on the version read
```

- **A repeated request** (a double click, two tabs, the plugin retrying after a timeout)
  stops at step 1, or loses step 2. Either way it does not reach step 3.
- **A request that arrives while the first is at Pey** finds an instrument marked `creating`
  and is answered `409 charge_in_progress`.
- **A timeout, a 5xx or an unreadable answer from Pey** is recorded as
  `pey_outcome_unknown`. The POST is not sent again, by the client, by the transport or by a
  later request.
- **A function that dies between steps 3 and 4** leaves the instrument `creating`. After 60
  seconds, longer than the function can run, the next request writes it off as `abandoned`.
  It is not sent again either.
- **Switching method** follows the same four steps on the charge alone. Step 2 is a write
  that only succeeds if the charge is still at the version that was read and still open, so
  two switches from the same read create one instrument, and a paid or expired charge never
  gets another.

Every instrument carries the charge's id in Pey's `metadata`, so a payment can be matched to
its charge even when the backend never learned the instrument's id.

## What Pey allows anyway

Nothing above can stop these, because Pey cannot cancel what it created. Each one is
recorded when Pey's webhook announces it and reported to the store as an extra payment
([payment-confirmation.md](payment-confirmation.md)); it never pays an order, and a refund
is manual, outside the plugin.

- **A QR paid twice.** Pey accepts any number of payments on a QR until it expires. The first
  pays the order; a later one is a duplicate. The window is kept at six minutes, and the
  payment page takes the QR away the moment the order is paid.
- **Two instruments of one charge both paid.** After switching, the earlier QR or push
  request stays payable until it expires. A buyer has to pay twice on purpose for this to
  happen.
- **A push request the backend thinks failed.** If Pey's answer was lost, the request may
  be on the buyer's phone all the same. No second push is sent while that one could still be
  accepted (`push_pending`), and if it is accepted the payment is matched through
  `metadata`.
- **A payment link paid late.** A link never expires at Pey, so it can be paid after its
  charge was discarded. This is why the plugin offers payment links only when the merchant
  turns them on. Such a payment never revives the order.

## What is stored

| Item | Holds |
| --- | --- |
| `ORDER#<store>#<order>` / `ORDER` | The id of the order's charge. Written once |
| `CHARGE#<id>` / `CHARGE` | Store, order, order key hash, amount in centavos, concept, status, expiry, a version, and the instruments with the ids Pey gave them |
| `CHARGE#<id>` / `PAYMENT#<transaction>` | A payment Pey confirmed for the charge, and what it did to it |

A buyer's phone number is used once, to send the push request. Only its last four digits are
stored, and it is never logged. Open charges are listed by expiry in the `gsi1` index
(`CHARGE#OPEN`), for the sweeper.

The charges function reads `STORE#` items, reads and writes `ORDER#` and `CHARGE#` items,
and may decrypt the store's Pey API key and nothing else.
