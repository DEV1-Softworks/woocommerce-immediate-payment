# Local development

`make up` starts a WooCommerce store at http://localhost:8080 and a local copy of the
backend at http://localhost:8787, connected to each other. This page covers what you do
with them: pay an order without a bank, run the browser tests, and take one real payment.

- [What runs](#what-runs)
- [Paying an order without a bank](#paying-an-order-without-a-bank)
- [Browser tests](#browser-tests)
- [A real payment from the local store](#a-real-payment-from-the-local-store)

## What runs

| Service | Where | What it is |
| --- | --- | --- |
| `wordpress` | http://localhost:8080 | The store: WordPress, WooCommerce, the plugin mounted from `plugin/cobro-inmediato/` |
| `backend` | http://localhost:8787 | The Lambda handlers behind `backend/local_adapter/`, which stands in for API Gateway, the queue triggers and the schedule |
| `dynamodb-local`, `kms`, `sqs` | inside Compose only | The table, the key that encrypts store credentials, and the queues |
| `cron` | - | Runs WordPress's scheduled events once a minute |
| `mailpit` | http://localhost:8025 | Catches every email the store sends |

The handlers are the ones that run in AWS; only what surrounds them is local. Everything
listens on the loopback interface only.

By default the backend does not talk to Pey. Pey has no sandbox, so `PEY_MODE=fake` swaps
the Pey client's transport for an in-process fake (`backend/src/pey_client/fake.py`) that
answers the same requests as `api.pey.mx`, following Pey's OpenAPI document. The client
code, the handlers and the plugin cannot tell the difference. The fake keeps what it was
asked for in a Compose volume, so a QR survives `make restart-backend` the way it would at
Pey; `make reset` wipes it with everything else.

## Paying an order without a bank

Nobody pays at the fake Pey until you do. Place an order in the store, choosing CoDi at the
checkout, leave its payment page open, and then:

```sh
make simulate-payment ORDER=123
```

```
Paid $50.00 MXN for order 123 with its QR (transaction 01M91RSHZ3N4H5R7W526ZKGJD8).
Pey's webhook was delivered once: 200
The backend asked Pey and the charge is now: paid.
```

The payment page notices within a few seconds and moves on to the order-received page, and
the order becomes "processing". The command pays whatever the buyer is looking at: the QR,
the request sent to a phone, or the payment link.

| Option | What it shows |
| --- | --- |
| `WEBHOOKS=2` | Pey delivers the same webhook twice (one `webhook-id`). The order changes once. |
| `WEBHOOKS=0` | The webhook is lost. The backend finds the payment the next time it asks Pey about the open charge, within a minute. |
| `AMOUNT=49.00` | The buyer pays another amount (a QR only). The charge becomes `amount_mismatch` and the order goes on hold. |
| `STORE=st_...` | Which store's order, when two stores connected to the local backend have the same order number. |

Run it again on a paid order and the QR is paid a second time, which Pey allows until the
QR expires: the order keeps its state and gets a note about the extra payment.

### What is simulated, and what is not

The command asks the local backend, at `POST /_fake-pey/payments`, to do two things:

1. play the buyer's bank: mark the instrument paid at the fake Pey;
2. play Pey: send the webhook Pey would send to `/v1/pey/webhooks/{store_id}`, signed with
   the store's Pey webhook secret.

Everything after that is the real code, exactly as in AWS. The webhook route verifies the
signature and dedups by `webhook-id`; the confirmer asks Pey (the fake) for the transaction
and compares store, charge and amount; the notifier signs a notification for the store; the
plugin verifies it and asks the backend before it touches the order. The simulator never
writes to a charge or an order.

The same request, for scripts and tests:

```sh
curl -sS -X POST http://localhost:8787/_fake-pey/payments \
  -H 'Content-Type: application/json' \
  -d '{"order_id": "123", "webhooks": 2}'
```

`/_fake-pey` exists only in the local adapter and only in fake mode. It is not a route of
the deployed API, the code is not in the Lambda package (`backend/local_adapter/` is never
bundled), and the fake Pey itself refuses to start inside Lambda.

## Browser tests

```sh
make setup-e2e      # once: Playwright and its Chromium
make e2e            # about three minutes
make e2e SLOW=1     # also waits for a charge to expire: about nine minutes more
```

The tests (`e2e/`, Playwright) drive a real browser against the running local store. They
need `make up` first, and they refuse to run unless the backend uses the fake Pey.

| File | What it proves |
| --- | --- |
| `tests/connection.spec.ts` | An administrator disconnects the store and connects it again through the wizard; the webhook URL is worked out in the page; a wrong code connects nothing; neither Pey credential is in the page or anywhere in WordPress's database. A connected store replaces its webhook secret, and its page has no field for a Pey API key outside the form that takes an onboarding code. A visitor who is not signed in cannot reach any of it. The order's page shows the charge and "Check now" works. |
| `tests/payments.spec.ts` | A buyer goes through the checkout and pays with the QR and with a request to their phone. The same webhook delivered twice changes the order once (one note, one email, stock reduced once). A second payment of a QR is noted and changes nothing. Another amount puts the order on hold. A payment whose webhook is lost is still found. With `SLOW=1`: an unpaid charge expires, the order is cancelled and the buyer is sent back to the checkout. |

What a run leaves behind: the orders it placed (their buyers are `e2e+...@example.com`), and
the sample products back at 100 in stock. It signs in as an administrator of its own,
`e2e-admin`, created for the run with a random password and deleted after it; the store's
own administrator is never touched. A failed test leaves a trace under `e2e/test-results/`:
`npx playwright show-trace <trace.zip>` replays it.

## A real payment from the local store

Pey has no test environment. The one way to see the real thing is a real payment of a
small amount, which is what Pey itself recommends.

```sh
make real-mode
```

This points the local backend at `api.pey.mx`, disconnects the store (it was connected with
a made-up API key, which must not be sent to Pey) and prints what to do next:

1. Open a tunnel to `http://localhost:8787` and note its https address. Pey has to reach
   the backend to deliver webhooks, and its portal only shows the webhook secret after a
   webhook URL is saved.
2. `make onboarding-code`
3. In the store's admin, **WooCommerce > Cobro Inmediato**: enter the tunnel's address as
   the backend URL, and the code. Save the webhook URL the page shows in Pey's portal, then
   enter your Pey API key and the webhook secret Pey reveals. Under **Advanced**, set the
   address of the store to `http://wordpress`. Connect.
4. Buy the $1 product and pay it from your banking app.

`make fake-mode` goes back. Things to know:

- **It is real money.** Pey cannot cancel a QR or refund a payment. Use the $1 product.
- The mode is kept in `docker/.env` (gitignored), so it survives `make down` and `make up`.
- Neither command switches while a charge is open: a charge belongs to the Pey it was
  created at, and the other one would report it unpaid. Wait until it is paid or expires.
- In real mode `make simulate-payment` and `make e2e` refuse to run and `make smoke` skips
  everything that connects a store or creates a charge: nothing automated ever runs
  against Pey. For the same reason no test covers the steps above; they are done by hand.
- Your Pey API key and webhook secret go from the browser to the backend once and stay in
  the local DynamoDB, encrypted with the local KMS key. They are never in WordPress, in
  `docker/.env` or in any file of the repository. `make reset` destroys them with the key.
