# Architecture

How Cobro Inmediato is put together, and why. For whoever takes the project over, reviews
it, or has to change it. Each part has a page of its own with the details; this one says
how they fit and links to them.

- [The parts](#the-parts)
- [Who trusts whom](#who-trusts-whom)
- [One payment, start to end](#one-payment-start-to-end)
- [The backend](#the-backend)
- [The data](#the-data)
- [The plugin](#the-plugin)
- [In AWS, and on a laptop](#in-aws-and-on-a-laptop)
- [The decisions behind it](#the-decisions-behind-it)

## The parts

```text
 buyer's browser                                              buyer's banking app
       │ checkout, payment page                                      │ pays (CoDi)
       ▼                                                             ▼
 WooCommerce store ───── signed requests ─────► backend ───────────► Pey API
 + the plugin (PHP) ◄─── signed notifications ─ (AWS, Python) ◄───── Pey webhooks (signed)
       │                                          │
   its own database                 DynamoDB · KMS · SQS · CloudWatch
```

- **The plugin** (`plugin/cobro-inmediato/`) adds a payment method to a WooCommerce store.
  It talks to one service, the backend, from the store's server. It never calls Pey, and
  the buyer's browser never talks to the backend.
- **The backend** (`backend/`, deployed by `infra/`) is an HTTP API on API Gateway with
  eight Python Lambda functions, one DynamoDB table, one KMS key, two SQS queues with their
  dead-letter queues, and a schedule. Every call to Pey and every webhook from Pey goes
  through it.
- **Pey** is the payment provider. Each store brings its own Pey account, so the money of
  an order goes to the merchant who sold it. Pey has no test environment: there is one
  API, and it moves real money.

The backend serves many stores at once. A store is a tenant: it has an id (`st_…`), its
own Pey credentials, its own two secrets, and it can reach nothing but its own charges.

## Who trusts whom

Nothing crosses between two parts without a signature, checked before the content is
read. All three hops use [Standard Webhooks](https://www.standardwebhooks.com): an id, a
timestamp good for five minutes, and an HMAC-SHA256 over both and the content.

| Hop | Signed with | Checked by | A repeat is stopped by |
| --- | --- | --- | --- |
| Store → backend | The store's `store_secret` | The Lambda authorizer, then the function behind the route | The request id, kept for ten minutes |
| Pey → backend | The store's Pey webhook secret | `pey_webhooks` | The `webhook-id`, kept for 72 hours |
| Backend → store | The store's `notify_secret` | The plugin's notify route | What is recorded on the order |

One request is not signed: `POST /v1/stores/connect`, because the store has no secret
yet. Its credential is a single-use onboarding code that the operator issues by hand
([store-api.md](store-api.md)).

A signature only says who is speaking. What moves money or an order is always asked for
again at the source:

- The backend marks a charge paid on what `GET /transaction/{id}` at Pey answers, never on
  what a webhook says ([payment-confirmation.md](payment-confirmation.md)).
- The plugin moves an order on what its own signed `GET /v1/charges/{id}` answers, never
  on what a notification says ([plugin.md](plugin.md)).

So a leaked webhook secret or a leaked `notify_secret` buys an attacker a request that
finds nothing. [security.md](security.md) goes through each secret and what its loss costs.

## One payment, start to end

**Before any payment, once per store.** The operator issues an onboarding code. The
merchant enters it in the plugin with their Pey API key and Pey webhook secret; the backend
checks the key with Pey, encrypts both credentials and answers with the store's two
secrets. The plugin keeps those two and forgets Pey's.

**Then, for each order:**

1. **Checkout.** The buyer chooses the method and places the order. The plugin asks the
   backend for the order's charge (`POST /v1/charges`): order number, a hash of the order
   key, the amount as text, a concept, and the way to pay. The plugin's checkout always
   starts with a QR; the API also takes `push` and `link`.
2. **One charge, one call to Pey.** The backend claims the order with a conditional write,
   records that it is about to call Pey, calls `POST /codi/qr` once with the store's key,
   and records the answer. A second request for the same order gets the same charge and no
   call to Pey ([charges.md](charges.md)).
3. **The payment page.** The store shows the QR, drawn in the browser from the text Pey
   returned. The buyer can ask for a request on their phone instead, or a payment link if
   the merchant allows them. Each is another instrument of the same charge. The page asks
   the store every three seconds, and the store asks the backend.
4. **The buyer pays** in their banking app.
5. **Pey sends a webhook** to the store's own URL at the backend. `pey_webhooks` verifies
   it, records the delivery and queues one question: "ask Pey about this transaction".
6. **The backend asks Pey.** `confirmer` reads the transaction with the store's key and
   checks that it is paid, that it belongs to this charge and that the amount is the
   charge's. One DynamoDB transaction records the payment and closes the charge.
7. **The store is told.** `notifier` signs a notification and posts it to the store. The
   plugin verifies it, reads the charge from the backend, and completes the order, once.
8. **The buyer** sees the order-received page, whichever of the three ways the store
   learned first: the payment page's own asking, the notification, or the scheduled check.

**When nobody pays,** `sweeper` asks Pey about the charge every minute while it is open,
and expires it about two minutes after its time ran out: six minutes for a charge with
one instrument, up to about 26 when the buyer kept switching method. The store is told
and cancels the order. An expired charge is never reopened: the buyer places a new order.

**When something is lost,** the next layer catches it. A lost webhook is found by the
sweeper within a minute. A lost notification is found by the payment page within seconds,
or by the plugin's scheduled check within five minutes.

## The backend

One description, `backend/src/cobro_inmediato/deployment.json`, lists the table's keys,
the functions, the routes, the queues and the schedule. The CDK app and the local adapter
both read it, so what runs on a laptop has the shape of what runs in AWS.

| Function | Run by | Time limit | Its job |
| --- | --- | --- | --- |
| `status` | `GET /v1/health` | 10 s | Says the backend is reachable |
| `authorizer` | API Gateway, before every signed route | 10 s | Verifies a store's signature and that the request is new |
| `stores` | `/v1/stores/…` | 29 s | Connects a store, rotates its secrets, replaces its Pey webhook secret |
| `charges` | `/v1/charges…` | 29 s | Creates an order's charge and its instruments at Pey |
| `pey_webhooks` | `POST /v1/pey/webhooks/{store_id}` | 10 s | Verifies a webhook, records it, queues the question |
| `confirmer` | The `confirmations` queue | 90 s | Asks Pey and closes the charge |
| `sweeper` | A schedule, every minute | 90 s | Asks Pey about every open charge, expires the ones that ran out |
| `notifier` | The `notifications` queue | 75 s | Signs an outcome and posts it to the store |

Each function has its own IAM role, its own log group and its own error alarm. What each
may touch:

| Function | Table items | May decrypt | May encrypt | Sends to |
| --- | --- | --- | --- | --- |
| `status` | None | Nothing | Nothing | - |
| `authorizer` | Reads `STORE#`, writes `NONCE#` | `store_secret` | Nothing | - |
| `stores` | Reads and writes `STORE#`, reads and deletes `ONBOARDING#` | Nothing | All four credentials | Pey (to check a key) |
| `charges` | Reads `STORE#`; reads and writes `ORDER#`, `CHARGE#` | Pey API key | Nothing | Pey |
| `pey_webhooks` | Reads `STORE#`; reads and writes `WEBHOOK#` | Pey webhook secret | Nothing | `confirmations` |
| `confirmer` | Reads `STORE#`; reads and writes `CHARGE#` | Pey API key | Nothing | Pey, `notifications` |
| `sweeper` | The same, and lists open charges | Pey API key | Nothing | Pey, `notifications` |
| `notifier` | Reads `STORE#` | `notify_secret` | Nothing | The store, over https |

The function that receives a store's Pey credentials can encrypt them and cannot read them
back. The function that faces the internet for Pey's webhooks can read one webhook secret
and no API key. `infra/tests/test_backend_stack.py` lists these permissions exactly, and
fails when one changes without the test.

The whole API is limited to 50 requests a second with bursts of 100, bodies of store
routes to 8 KiB, and a webhook's to 256 KiB.

The code is layered the same way in every function:

- `handlers/<function>.py` is the Lambda entry point: it decodes, checks and answers.
- `cobro_inmediato/` holds the rules: `stores.py`, `charges.py`, `confirmation.py`,
  `credentials.py` (the only door to a stored secret), `store_auth.py` (signatures),
  `queues.py`.
- `pey_client/` is the only code that talks to Pey: typed, with timeouts, retries for
  `GET` alone, and a fake that answers the same requests from Pey's OpenAPI document.

## The data

One DynamoDB table, on demand, with point-in-time recovery. Items differ by the prefix of
their partition key, and a function's role names the prefixes it may use.

| Item (`pk` / `sk`) | Holds | Kept |
| --- | --- | --- |
| `STORE#<store>` / `STORE` | Status, the store's address, when it connected | Until removed |
| `STORE#<store>` / `CREDENTIAL#<purpose>` | One credential, as a KMS ciphertext | Until replaced |
| `ONBOARDING#<store>` / `ONBOARDING` | The hash of a code not yet used | 72 hours at most |
| `NONCE#<store>#<request id>` / `NONCE` | A request id already seen | 10 minutes |
| `ORDER#<store>#<order>` / `ORDER` | Which charge the order has. Written once | Until removed |
| `CHARGE#<charge>` / `CHARGE` | Amount, status, expiry, instruments, a version | Until removed |
| `CHARGE#<charge>` / `PAYMENT#<transaction>` | A payment Pey confirmed, and what it did | Until removed |
| `WEBHOOK#<store>#<hash>` / `WEBHOOK` | That a delivery from Pey was seen | 72 hours |

The index `gsi1` lists the open charges by expiry, for the sweeper. Nothing deletes a
store, an order or a charge: they are the record of what was collected.

What the table never holds: a credential in the clear, a full phone number (the last four
digits only), a payer's name, bank or CLABE, a webhook's body.

**Credentials** are encrypted one by one with `kms:Encrypt`, under a context that names
the store and the purpose, and read with one `kms:Decrypt` per use, never cached. The key's
policy names each function and the purposes it may use; the AWS account itself may
administer the key and may not decrypt with it ([credential-storage.md](credential-storage.md)).

**Whatever must happen once** is a conditional write, not a read followed by a write:
claiming an order, recording a request id or a webhook, closing a charge.

## The plugin

| Part | Does | Code |
| --- | --- | --- |
| Gateway | The payment method at the classic and the block checkout | `Gateway.php`, `BlocksPayment.php` |
| Payment page | QR, request to a phone, link, countdown; asks the store, not the backend | `PaymentPage.php`, `Rest/ChargeRoutes.php`, `assets/js/payment-page.js` |
| Backend client | Signs and sends the store's requests | `Backend/Client.php`, `Backend/RequestSigner.php` |
| Order transitions | Applies a final charge to an order, once, under a lock | `OrderCharges.php`, `OrderLock.php` |
| Notify receiver | Verifies a notification, then reads the charge | `Rest/NotifyRoute.php`, `Notifications.php` |
| Scheduled check | Every five minutes, for orders still unpaid | `Reconciler.php` |
| Connection | The wizard, the admin page, `wp cobro-inmediato` | `Admin/`, `Connection.php`, `Cli/Command.php` |

The plugin stores the backend's address, the store's id and its two secrets, and on each
order the charge's id, its status and expiry, and what was already applied or noted. It
has no runtime dependency beyond WordPress and WooCommerce: the signature code is its
own, held to the same test vectors as the backend's, and the one bundled script draws the
QR code ([plugin.md](plugin.md)).

## In AWS, and on a laptop

| In AWS (`make deploy`) | Locally (`make up`) |
| --- | --- |
| API Gateway HTTP API, Lambda authorizer | `backend/local_adapter/`, which builds the same events |
| Lambda functions | The same handlers, in one process |
| DynamoDB | DynamoDB Local |
| KMS key with its policy | local-kms (no policies: those are covered by template tests) |
| SQS queues, event source mappings | ElasticMQ, polled by the adapter |
| EventBridge schedule | The adapter's clock |
| Pey | An in-process fake, unless `make real-mode` |
| A merchant's store | A WooCommerce store in Docker, connected by `make up` |

The CDK app has two stacks. `CobroInmediatoBackend` is the product.
`CobroInmediatoDemoStore` is a WooCommerce store on one EC2 instance behind CloudFront, to
show the product working; the backend needs nothing from it
([deployment.md](deployment.md)). Both name no account and no region.

## The decisions behind it

- **The plugin never holds a Pey credential.** A WordPress database is the least defended
  place in this system. What a store holds signs requests to the backend and nothing else.
- **A POST to Pey is never sent twice.** Pey has no idempotency keys and cannot cancel
  what it created, so a retried POST is a second thing the buyer can pay. The intention is
  written before the call and the outcome after it; an unknown outcome stays unknown.
- **One order has one charge, and an expired charge is discarded.** The owner's decision:
  a duplicate charge is worse than a buyer who has to start over.
- **A webhook is a hint.** Pey's events have no published schema, and a payload can be
  forged with a stolen secret. Only the id is taken from it.
- **Expiry is ours.** Pey reports no failed or expired charge, so the sweeper ends them,
  and only after asking Pey.
- **The store learns of a payment three ways** (the page, the notification, the scheduled
  check), because any one of them can be down.
- **Credentials go through KMS one by one.** No data keys and no cache: every use is a
  CloudTrail record, and a function can be limited to one purpose.
- **Pey's documentation is silent in places.** Each assumption made for one is marked
  `TODO(pey-docs)` in the code and listed in [known-gaps.md](known-gaps.md).

Where the result differs from the first plan for the project is listed in
[HANDOVER.md](../HANDOVER.md#differences-from-the-original-plan).
