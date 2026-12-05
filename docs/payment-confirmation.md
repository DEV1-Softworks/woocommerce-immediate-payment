# Payment confirmation

How a charge becomes `paid`, `expired` or `amount_mismatch`, and what to do when part of
that stops working. For whoever operates or reviews the backend. What the store hears
afterwards is in [notifications.md](notifications.md), and how a charge comes to exist in
[charges.md](charges.md).

## The rule

**A webhook never pays an order.** A webhook from Pey, or the passing of a minute, is only a
reason to ask Pey. The backend asks with the store's own API key and a charge changes only
on what Pey answers:

1. Pey says the transaction is `PAID`.
2. The transaction belongs to the charge. It carries the charge's id, the store's id and the
   instrument's number in the metadata the backend attached when it created the instrument,
   the charge is that store's, and it agrees with that instrument: a push payment is the
   transaction Pey announced when the request was sent, and a QR payment is one of the
   transactions Pey lists for that QR.
3. Its amount (`amountBreakdown.base`) is the charge's amount, to the centavo. If it is not,
   the charge becomes `amount_mismatch` and the merchant decides.

A forged webhook, even one signed with a stolen webhook secret, therefore gets as far as a
`GET` to Pey that finds nothing.

## The path of a payment

```text
Pey ── POST /v1/pey/webhooks/{store_id} ──► pey_webhooks ──► confirmations queue
                                                                   │
                        every minute ──► sweeper                   ▼
                                            │                  confirmer
                                            └──── asks Pey ────────┤
                                                                   ▼
                                               charge closed once (DynamoDB transaction)
                                                                   │
                                                                   ▼
                                               notifications queue ──► notifier ──► store
```

| Function | Run by | Does |
| --- | --- | --- |
| `pey_webhooks` | Pey, over HTTP | Verifies, records the delivery, queues "ask Pey about this" |
| `confirmer` | `confirmations` queue | Asks Pey and closes the charge |
| `sweeper` | A schedule, every minute | Asks Pey about every open charge and expires the ones that ran out |
| `notifier` | `notifications` queue | Signs the outcome and POSTs it to the store |

## Receiving a webhook

`POST /v1/pey/webhooks/{store_id}` is public and signed by Pey with Standard Webhooks. Each
store has its own URL, so the path says whose secret signs the request. The steps, stopping
at the first that fails:

| Step | Check | On failure |
| --- | --- | --- |
| 1 | The store id has the shape of one | `404 store_not_found` |
| 2 | The body is at most 256 KiB | `413 body_too_large` |
| 3 | `webhook-id`, `webhook-timestamp` and `webhook-signature` are well formed, and the timestamp is within five minutes | `401 invalid_signature` |
| 4 | The store exists and is active | `404 store_not_found` |
| 5 | The signature over the raw body verifies with the store's Pey webhook secret | `401 invalid_signature` |

Steps 1 to 3 read no data and decrypt nothing. Only after step 5 is the body parsed, and
only for two things: the event `type`, and the id to ask Pey about.

| Event | Queued |
| --- | --- |
| `codi.qr.payment_received`, `codi.pn.payment_received` | Ask about `transactionId` |
| `payment_link.status_updated` | Ask about `paymentLinkId` |
| `bank.account.updated`, an unknown type, a body that is not what we expect | Nothing |

The answer is `200 {"received": true}` once the work is on the queue, and also when there is
nothing to do, so that Pey stops sending the event. The amount, the metadata and the payer's
account in the payload are not read, not logged and not stored.

**Deduplication.** A delivery is recorded as `WEBHOOK#<store>#<sha-256 of webhook-id>` with
a conditional write and a TTL of 72 hours. A second delivery with the same id is answered
`200` and queues nothing, unless the first never reached the queue (the function died in
between): then it is queued now. If the queue cannot be reached the answer is `500`, and
Pey's redelivery, or the sweeper, picks the payment up.

## Confirming

The confirmer takes `{"kind", "store_id", "id"}` from the queue, decrypts the store's API
key once and asks Pey:

- **A transaction** (QR or push): `GET /transaction/{id}`, then the three checks above.
- **A payment link**: `GET /payment-link/{id}` for the list of its payments, then each
  payment through `GET /transaction/{id}`, with the same checks. The link itself must be one
  the charge created.

What it finds is recorded with `ChargeBook.record_payment`: one DynamoDB transaction that
writes a `PAYMENT#<transaction id>` item, if absent, and closes the charge, if it is still
open and unchanged since it was read. So a transaction is recorded once however many times
it is confirmed, and of two things racing for an open charge (two payments, or a payment
and an expiry) exactly one closes it.

| Outcome of a payment | When | Charge |
| --- | --- | --- |
| `applied` | The charge was open and the amount is the charge's | `paid` |
| `amount_mismatch` | The charge was open and the amount differs | `amount_mismatch` |
| `duplicate` | The charge was already `paid` or `amount_mismatch` | Unchanged |
| `late` | The charge had `expired` | Unchanged |

A `duplicate` or `late` payment never pays or revives an order. It is kept, the store is
told (`charge.extra_payment`) and any refund is manual: Pey has no refund API.

| What the confirmer finds | It does |
| --- | --- |
| Pey does not know the transaction or link under this key | Drops the message |
| It belongs to no charge of this store (a sale the merchant made elsewhere) | Drops the message |
| The transaction is still `PENDING` | Tries again later |
| Pey fails, limits or rejects the key, or the charge is busy | Tries again later |
| The store has no API key any more | Drops the message, with a warning in the log |

## Expiring

Pey has no event for a charge nobody paid, so the sweeper ends those. Every minute it lists
up to 300 open charges, the one that expires first at the head, and for each store decrypts
the API key once and reviews each charge:

1. Ask Pey about every instrument the charge has: the transactions of its QR, the
   transaction of its push request, the payments of its link. Whatever was paid goes through
   the same checks and the same `record_payment`. **This is what makes a lost webhook only a
   delay of about a minute.**
2. If the charge is still open, 90 seconds past its expiry and not at Pey right now, close
   it as `expired`, on the condition that it did not change since step 1.

A charge is therefore never expired without Pey having been asked first. One exception: a
charge Pey could not be asked about for 24 hours (the store's key was revoked, say) is
expired anyway with `"reason": "unverified"` and an error in the log, so that it does not
stay open for ever. The merchant should check their Pey account for that order.

A store whose key Pey rejects or limits is left for the next run without holding back the
others. Runs can overlap: everything they write is conditional.

## Queues and retries

| Queue | Consumer | Tries | Then |
| --- | --- | --- | --- |
| `confirmations` | `confirmer` | 8, over about 45 minutes | Dead-letter queue |
| `notifications` | `notifier` | 12, over about 1 h 45 min | Dead-letter queue |

A message that fails comes back after 30 seconds, then 1, 2, 4 and 8 minutes, then every 15.
One bad message does not hold back its batch. Dead-letter queues keep messages for 14 days,
and their URLs are stack outputs (`ConfirmationsDeadLettersUrl`,
`NotificationsDeadLettersUrl`). No message holds a secret, a phone number or a CLABE.

## Alarms, and what to do

Both dead-letter queues alarm on the first message, to the stack's alarm topic.
[operations-runbook.md](operations-runbook.md#dead-letter-queues) has the commands to look
at a dead-letter queue, replay it and empty it.

- **`ConfirmationsDeadLettersAlarm`.** A webhook's work was given up. The sweeper has
  normally settled the charge meanwhile: look the charge up before anything else. A message
  whose log lines say `defect` is a bug of ours, not a payment in danger; the log names the
  class and the line.
- **`NotificationsDeadLettersAlarm`.** A store did not take a notification for almost two
  hours: it was down, it answered with an error, or its address stopped being public. The
  order is not lost, because the plugin also asks for its charges on its own schedule. Once
  the store is back, the message can be moved to the queue again (a redrive).
- **`store left for the next run`** in the sweeper's log, every minute for the same store:
  its API key stopped working. Its charges cannot be confirmed until the administrator
  reconnects.
- **`pey webhook refused`** with `signature does not verify`, repeatedly for one store: the
  webhook secret it gave is not the one in Pey's portal. Payments are still confirmed by the
  sweeper; the administrator should rotate the secret.

## What is stored

| Item | Holds | Kept |
| --- | --- | --- |
| `WEBHOOK#<store>#<hash>` / `WEBHOOK` | Event type, when it came, when it was queued | 72 hours |
| `CHARGE#<id>` / `PAYMENT#<transaction>` | Amount, when it was paid, the tracking key, the outcome | With the charge |

A payer's name, bank and CLABE are never stored or logged.

## Permissions

| Function | Table | Decrypts | Sends to |
| --- | --- | --- | --- |
| `pey_webhooks` | Reads `STORE#`, reads and writes `WEBHOOK#` | Pey webhook secret | `confirmations` |
| `confirmer` | Reads `STORE#`, reads and writes `CHARGE#` | Pey API key | `notifications` |
| `sweeper` | The same, and lists open charges in `gsi1` | Pey API key | `notifications` |
| `notifier` | Reads `STORE#` | `notify_secret` | The store, over HTTPS |

## Limits to know

- **A second payment whose webhook is lost goes unseen.** Once a charge is closed the
  sweeper stops asking about it, so a `duplicate` or `late` payment is only noticed through
  its webhook.
- **Polling costs calls to Pey.** Each open charge is one to three `GET`s a minute for its
  six minutes. Pey does not publish its rate limit ([known-gaps.md](known-gaps.md), gap 3);
  a store that is limited is skipped until the next minute.
- **Pey does not say whether it redelivers.** Nothing here depends on it.

## What it costs

All of it is pay-per-use, and small: the sweeper runs 43,200 times a month (a short run
when no charge is open), each queue and dead-letter queue is billed per request, and the two
dead-letter alarms are standard CloudWatch alarms. [Deployment](deployment.md) has the
whole list.

## Trying it locally

`make up` starts a local SQS next to the backend. The backend creates the two queues and
their dead-letter queues there, feeds the confirmer and the notifier from them, and runs
the sweeper every minute. `make smoke` delivers a webhook signed with a throwaway store's
Pey secret, twice, and a forged one, and checks that the first is accepted and worked off,
the second is not queued again and the forged one is refused. A whole simulated payment,
from checkout to a completed order, is `make simulate-payment` and the browser tests
([local-development.md](local-development.md)).
