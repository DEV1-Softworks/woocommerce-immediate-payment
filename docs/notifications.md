# Notifications to the store

What the backend tells a store about its charges, and what the store must do with it. For
whoever writes or reviews the plugin's receiver. How the backend reaches these outcomes is
in [payment-confirmation.md](payment-confirmation.md).

## The request

```http
POST <site_url>/?rest_route=/cobro-inmediato/v1/notify
Content-Type: application/json
User-Agent: CobroInmediato-Notifier/1
webhook-id: ch_2f1c9a7e5b3d4c6f8a0b1c2d3e4f5a6b.paid
webhook-timestamp: 1796407392
webhook-signature: v1,<base64>
```

- `site_url` is the address the store gave when it connected. `?rest_route=` reaches the
  WordPress REST API whatever the site's permalink settings are.
- The signature is Standard Webhooks, made with the store's `notify_secret` over
  `<webhook-id>.<webhook-timestamp>.<body>`, the body byte for byte as sent. It is signed
  at the moment of each delivery, so a retry carries a fresh timestamp and, after
  `rotate-secret`, the new secret.
- The backend waits 8 seconds for an answer and does not follow redirects. A site that
  answers its own address with a redirect (to `www.`, to another path) never receives
  anything: `site_url` must be the address that answers.

## The body

```json
{
  "type": "charge.paid",
  "charge_id": "ch_2f1c9a7e5b3d4c6f8a0b1c2d3e4f5a6b",
  "order_id": "1001",
  "order_key_hash": "<sha-256 of the WooCommerce order key, hexadecimal>",
  "status": "paid",
  "amount": "150.00",
  "occurred_at": "2026-12-04T18:03:12+00:00",
  "payment": {
    "transaction_id": "01JE8Q0V7N1M2K3J4H5G6F7D8S",
    "amount": "150.00",
    "paid_at": "2026-12-04T18:03:05+00:00",
    "tracking_key": "…"
  }
}
```

`amount` is the charge's amount and `payment.amount` what was paid, both as text with two
decimals. `status` is the charge's status after the event, and `occurred_at` is when the
charge was closed. `paid_at` and `tracking_key` are `null` when Pey did not report them.
Nothing about the payer is included.

| `type` | `webhook-id` | `status` | Extra fields | The plugin's part |
| --- | --- | --- | --- | --- |
| `charge.paid` | `<charge_id>.paid` | `paid` | `payment` | Complete the order |
| `charge.expired` | `<charge_id>.expired` | `expired` | `reason`, sometimes | Cancel the order and restock |
| `charge.amount_mismatch` | `<charge_id>.amount_mismatch` | `amount_mismatch` | `payment` | Put the order on hold for the merchant |
| `charge.extra_payment` | `<charge_id>.extra_payment.<transaction_id>` | As it was | `payment`, `reason` | Add an order note for the merchant. Never change the order's status |

`reason` on `charge.expired` is `unverified` when Pey could not be asked for a day before
the charge was closed: the order is cancelled, and the note should tell the merchant to
check their Pey account. On `charge.extra_payment` it is `duplicate` (the charge was already
paid or on hold) or `late` (the charge had expired). An extra payment is money the merchant
received and the order did not need; a refund is theirs to make, outside the plugin.

## What the receiver must do

1. **Verify, then parse.** Check the signature over the raw body with `notify_secret`, and
   that the timestamp is within five minutes, before decoding anything. Answer `401`
   otherwise.
2. **Take each `webhook-id` once.** Record it with a TTL, and answer `200` to one already
   seen without doing anything. The same notification can arrive more than once: after an
   answer that got lost, or when the backend reached the same outcome twice.
3. **Match the order.** `order_id` must be an order of this gateway whose stored charge is
   `charge_id` and whose order key hashes to `order_key_hash`. Answer `200` and do nothing
   when it does not match: a retry would not change that.
4. **Apply it once.** A transition is applied only from the state it expects, so a
   notification for an order already completed, cancelled or on hold changes nothing.
5. **Answer fast.** Any `2xx` ends the matter. Anything else, or no answer in 8 seconds, is
   delivered again.

Notifications of one charge can arrive in any order, and one can be missing for hours. The
plugin must not depend on them alone: it also asks `GET /v1/charges/{charge_id}` while the
buyer is on the payment page and from its scheduled reconciler, and applies the same
transitions from that answer.

## What the plugin's receiver does

It does all of the above, and is stricter in one way: **a notification is a reason to ask,
not the evidence.** After verifying the signature and matching the order, the plugin reads
the charge with its own signed `GET /v1/charges/{charge_id}` and moves the order by that
answer. A `notify_secret` that leaked from a store's database is therefore not enough to
mark an order as paid. The backend should expect one such request per delivery.

| The plugin answers | When |
| --- | --- |
| `200` | Acted on, already acted on, of a `type` it does not know, or about no order it has |
| `400` | Verified, but not a notification of this document: a field is missing or malformed |
| `401` | Not verified: no or wrong signature, a timestamp more than five minutes off, a store that is not connected, a body over 16 KiB |
| `503` | It could not read the charge from the backend, the charge is not yet what the notification says, or the order was busy. Deliver it again |

- Step 2 is kept on the order, not in a table with a TTL: the final status applied to an
  order is recorded in its meta, and so is the id of each `charge.extra_payment` and of an
  `unverified` expiry already noted. A delivery repeated days later, after a redrive from
  the dead-letter queue, still finds it there. Both are read and written under a lock of
  the order.
- From a notification's body the plugin uses the `type`, the three fields that match the
  order, and, for the note of an extra payment only, `payment.transaction_id`,
  `payment.amount` and `reason`. An order's status, transaction and amounts always come
  from the charge it reads.

## Retries

A delivery that fails is repeated after 30 seconds, then 1, 2, 4 and 8 minutes, then every
15, twelve tries in all over about 1 h 45 min. After that the message goes to a dead-letter
queue that alarms the operator, who can send it again once the store is back.

Outside the local stack the backend only delivers to `https` addresses on the public
internet. A store behind a private address, or one whose name stops resolving, gets nothing.
