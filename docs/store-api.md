# Connecting a store and signing its requests

How a WooCommerce store becomes a tenant of the backend, and how the backend tells that
store's requests from anyone else's. For whoever operates the backend, and for whoever
writes or reviews the code on either side of the wire.

## Connecting, step by step

1. **The operator issues an onboarding code** and sends it to the store's administrator over
   a private channel:

   ```sh
   cd backend
   uv run python scripts/issue_onboarding_code.py --table <TableName>   # a stack output
   make onboarding-code                                                 # the local stack
   ```

   The code is `<store_id>.<secret>`, for example `st_0123456789abcdef01234567.kJ3…`. It is
   printed once, works for one connect, and expires after 72 hours at most (`--hours`). The
   table holds only a SHA-256 of the secret part. Issuing a code does not create the store.
2. **The plugin shows the store's Pey webhook URL.** It needs no call for this: the URL is
   `<backend URL>/v1/pey/webhooks/<store_id>`, and the store id is the first part of the
   code.
3. **The administrator saves that URL in the Pey portal.** Pey then reveals the webhook
   secret (`whsec_…`). One Pey API key has one webhook URL, so the key must not be shared
   with another integration.
4. **The plugin sends one connect request** with the code, the Pey API key and the Pey
   webhook secret. The backend asks Pey whether the key is real, encrypts both credentials,
   creates the store and answers with the store's own two secrets. The plugin keeps those
   two and forgets the rest.

There is no endpoint that says whether a code is valid, and a malformed, unknown, expired
or used code all get the same answer. One thing can be learned without spending a code: a
valid code sent with a Pey API key that Pey rejects is answered `422 pey_key_rejected`
and stays usable, so that a mistyped key can be corrected. Whoever holds a code can
therefore tell it is valid; nobody can guess one.

A store that lost its secrets, or whose credentials stopped decrypting, connects again with
a code issued for it: `--store-id st_…` (locally `make onboarding-code STORE=st_…`). That
replaces its Pey credentials and both secrets and keeps its id, so the webhook URL saved in
Pey stays valid. A newer code for the same store cancels the older one.

**Connecting again is also the only way to change a store's Pey API key.** The key decides
whose Pey account the store's buyers pay into. `store_secret` is kept in the store's
WordPress, so it must not be enough to change that: no signed route takes a Pey API key
(`test_a_signed_request_cannot_change_the_pey_api_key`), and a new key needs a code that
only the operator can issue.

## Endpoints

The endpoints for charges are in [charges.md](charges.md). All under `/v1`. Bodies are JSON objects of at most 8 KiB with exactly the fields listed:
an unknown field is refused. Every answer carries `Cache-Control: no-store`.

### `POST /stores/connect`

The only request that is not signed: the store has no secret yet, and the code is its
credential.

```json
{
  "onboarding_code": "st_0123456789abcdef01234567.kJ3…",
  "pey_api_key": "…",
  "pey_webhook_secret": "whsec_…",
  "site_url": "https://tienda.example"
}
```

`site_url` is where the backend will send its notifications, so it must be `https`, with no
credentials, query or fragment. `201`:

```json
{
  "store_id": "st_0123456789abcdef01234567",
  "store_secret": "whsec_…",
  "notify_secret": "whsec_…",
  "pey_webhook_url": "https://<api>/v1/pey/webhooks/st_0123456789abcdef01234567"
}
```

`store_secret` signs the store's requests to the backend. `notify_secret` verifies the
backend's notifications to the store. Both are shown in this answer and never again.

The backend cannot check the Pey webhook secret at connect time: Pey offers nothing to
check it against. A mistyped one shows up as failed signatures on the first webhooks, and
is replaced with `PUT …/pey-webhook-secret`.

### `GET /stores/{store_id}` (signed)

`200` with `store_id`, `status`, `site_url` and `connected_at`. The plugin uses it to test
its connection.

### `POST /stores/{store_id}/rotate-secret` (signed)

Replaces `store_secret` and `notify_secret` and answers `200` with the new pair. The old
pair stops working at once. If the answer is lost on the way, the store is locked out and
has to connect again with a new code.

### `PUT /stores/{store_id}/pey-webhook-secret` (signed)

`pey_webhook_secret`, after the merchant rotated it in the Pey portal. `204`. Pey is not
asked anything. Any other field is a `400`, `pey_api_key` included: a key is never taken
from a signed request, and is changed only by connecting again with a code issued for the
store.

Pey answers a key about its own transactions only. A charge that is open when a store
connects again with another key cannot be confirmed with the new one and expires unpaid,
so a key is best changed while no order awaits payment
([operations-runbook.md](operations-runbook.md#rotating-secrets)).

### Errors

Errors of the backend's own are `{"error": {"code": "…", "message": "…"}}`. A message never
repeats a value from the request.

| Status | `code` | Meaning |
| --- | --- | --- |
| 400 | `invalid_request` | Not JSON, a missing or unknown field, or a value of the wrong shape |
| 401 | `body_not_signed` | The signature is valid but the body is not the one that was signed |
| 403 | `invalid_onboarding_code` | The code is malformed, unknown, expired, used or replaced |
| 403 | `forbidden` | A store acting on another store, or a store that is not active |
| 413 | `body_too_large` | More than 8 KiB |
| 422 | `pey_key_rejected` | Pey did not accept the API key |
| 502, 503 | `pey_unavailable` | Pey did not answer, or is rate limiting (`Retry-After`) |

A request refused by the authorizer never reaches the backend's code and gets API Gateway's
own answer: `401 {"message":"Unauthorized"}` when one of the five headers is missing, and
`403 {"message":"Forbidden"}` for everything else. The reason is in the authorizer's log
(`store request denied`, with `reason` and the store id), not in the answer.

## Signing a request

Every route except `connect` and `health` is signed by the store, following
[Standard Webhooks](https://www.standardwebhooks.com) with two extra headers:

| Header | Value |
| --- | --- |
| `cobro-store-id` | The store's id |
| `cobro-content-sha256` | SHA-256 of the request body, lower-case hexadecimal (of the empty string when there is no body) |
| `webhook-id` | An id used for this request only: 16 to 128 characters of `A-Za-z0-9_.-` |
| `webhook-timestamp` | Now, in seconds since the epoch |
| `webhook-signature` | `v1,` + base64 of HMAC-SHA256 over the signed content |

The key is the base64-decoded part of `store_secret` after `whsec_`. The signed content is
`{webhook-id}.{webhook-timestamp}.{payload}`, and the payload is one line naming the request
and the body's hash:

```text
POST /v1/charges
abb7e3a27dd7bab394d117febabe52f8efd88cde1b49c171edad441f977649fe
```

that is, the method in capitals, a space, the path (followed by `?` and the raw query string
when there is one), a line feed, and the value of `cobro-content-sha256`. Sign the path
exactly as it is sent; the paths of this API only hold characters that need no escaping.

### Why the body is signed through its hash

An HTTP API never hands the request body to a Lambda authorizer. So the check has two
halves:

1. The **authorizer** verifies the headers, the five-minute tolerance, the signature with
   that store's `store_secret`, and that the `webhook-id` is new. It then vouches for the
   store id and the body hash.
2. The **function behind the route** compares the hash of the body it received with the one
   the authorizer vouched for, before parsing anything (`store_auth.signed_body`). It needs
   no secret for that.

The signature also covers the method and the path, so a signed request cannot be replayed
against another route, and the `webhook-id` is recorded for ten minutes (a `NONCE#` item),
so it cannot be replayed against the same one. The id is recorded only after the signature
verified: an unauthenticated caller cannot make the backend write.

### Test vector

[`backend/tests/vectors/store-request.json`](../backend/tests/vectors/store-request.json)
holds one signed request with a made-up secret. The backend's tests reproduce it with plain
HMAC and with `store_auth.sign_request`, the reference implementation, and the plugin's
tests reproduce it with its own signer (`tests/RequestSignerTest.php`).

## What the backend stores for a store

| Item | Holds |
| --- | --- |
| `STORE#<id>` / `STORE` | `status`, `site_url`, `connected_at`, `created_at` |
| `STORE#<id>` / `CREDENTIAL#<purpose>` | A KMS ciphertext of `pey_api_key`, `pey_webhook_secret`, `store_secret` or `notify_secret` ([how](credential-storage.md)) |
| `ONBOARDING#<id>` / `ONBOARDING` | The hash of a pending code, until it is used or 72 hours pass |
| `NONCE#<id>#<webhook-id>` / `NONCE` | A used request id, for ten minutes |

Connecting is one DynamoDB transaction: the code is deleted, the store is created and the
four credentials are written together or not at all. Two requests racing with the same code
cannot both win, and a store is never half connected.

Each function reaches only its own items. The authorizer reads `STORE#` items, writes
`NONCE#` items and may decrypt `store_secret` only. The stores function reads and writes
`STORE#` and `ONBOARDING#` items and may encrypt; it can decrypt nothing, not even the
secrets it has just issued.

## Trying it locally

`make smoke` runs the whole path against the local stack: a code from the operator's CLI, a
connect against the fake Pey, a signed request, and then a replayed one, an unsigned one and
one whose body was swapped, all three refused. The store it creates is removed afterwards.
The local backend accepts `http` store URLs (`ALLOW_HTTP_STORE_URLS`, which the backend
refuses to honour in AWS).
