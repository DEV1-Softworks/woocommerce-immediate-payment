# Known gaps in the Pey API documentation

Points where https://docs.pey.mx (OpenAPI version `2026-10-20`) is silent or ambiguous, and
the defensive assumption the integration makes for each. For Pey, who can answer them, and
for whoever maintains the integration until then.

The list comes from a full read of the docs on 2026-12-03 and was revised as each feature
was built. **No assumption here has been checked against the real Pey yet:** Pey has no
test environment, and the automated tests run against a fake built from the same docs.
The first real payments will confirm some entries and correct others.

- Each entry says what is undocumented, then what the code does meanwhile.
- In the code, an assumption is marked `TODO(pey-docs)` with the number of its entry.
  [The table at the end](#where-each-assumption-is-in-the-code) lists every marker.
- An answer from Pey to any question below lets the assumption be replaced by the
  documented behaviour.

## Authentication and API keys

1. **Response for an invalid or revoked API key.** No endpoint documents a 401, and the only
   documented 403 (`FORBIDDEN`, in Pey's error envelope) is for a payment link of another
   account. Some endpoints list a 400 with type `AUTH_ERROR`, or `INVALID_REQUEST` with the
   message "apiKeyId not included in request". *Assumption:* a 401, a 403 that does not carry
   Pey's error envelope (it would come from the gateway in front of the API) and any
   `AUTH_ERROR` mean the key was rejected (`PeyAuthError`). The call is not retried and the
   store is flagged as needing to reconnect. A 400 `INVALID_REQUEST` stays a plain rejected
   request, because the same type is used for malformed bodies.
2. **No way to inspect a key.** No endpoint returns the key's own id, or whether it has a
   CoDi payment account. `GET /transaction/api-key` proves the key is live, nothing more.
   *Assumption:* connect validates with that call; a key without CoDi only shows up on the
   first charge (`INVALID_STATE`), which the store sees as a failed charge with a clear
   message. The `apiKeyId` is learned from the first verified webhook. The format of a key
   (prefix, length, alphabet) is not documented either, so connect only refuses what could
   not be a header value (empty, over 512 characters, spaces, non-ASCII) and lets Pey judge
   the rest.
3. **Rate limits.** Every endpoint can return `429 CALL_LIMIT_REACHED` "for the current
   period", but the limit, the period and any `Retry-After` header are undocumented.
   *Assumption:* GETs back off (three attempts inside a 15-second budget) and honour
   `Retry-After` when it fits that budget; POSTs fail at once and are never sent again.
   The backend asks Pey about each open charge once a minute (one to three GETs, for the
   six minutes a charge lives). A store that is limited is skipped until the next minute.

## Webhooks

4. **Delivery guarantees.** Retry schedule, number of attempts, timeout, ordering and the
   effect of a non-2xx response are undocumented. *Assumption:* deliveries can be late,
   repeated, reordered or lost. The backend acknowledges fast, dedups by `webhook-id`, and
   also asks Pey every minute about each charge that is still open, so a lost webhook only
   delays an order ([payment-confirmation.md](payment-confirmation.md)). One case does
   depend on the webhook: a second payment for a charge that is already closed is only
   noticed when its webhook arrives.
5. **One webhook URL per API key.** The docs state this. A store must therefore give the
   plugin an API key that no other integration uses, or the other integration stops
   receiving events. The secret is shown only after the URL is saved in the portal, and
   the URL names the store (`/v1/pey/webhooks/{store_id}`), so the store has to know its
   id before it can hand over the secret. *Design:* the onboarding code carries the id.
   The operator's CLI allocates the `store_id` and prints the code as `<store_id>.<secret>`
   (only a hash of it is stored). The plugin works out the webhook URL from the backend URL
   and the code, with no call to the backend, and shows it. The administrator saves it in
   the Pey portal and copies the secret Pey then reveals, and the plugin sends the code, the
   API key and the webhook secret in a single connect request. Both credentials still travel
   once, in that request, and a store is never half connected. Two consequences:
   - A webhook secret typed wrongly cannot be detected at connect time: Pey offers nothing
     to check it against. It shows up as refused signatures in the backend's log on the
     first webhooks, and payments are still confirmed by polling (gap 4). Nothing is
     written on the store for it: the route is public, so anyone could raise that flag for
     any store. The administrator replaces the secret with
     `PUT /v1/stores/{store_id}/pey-webhook-secret` ([store-api.md](store-api.md)), the same
     call used after rotating it in Pey.
   - Events that Pey sends between saving the URL and connecting meet a store that does
     not exist yet and are answered with a 404. Whether Pey redelivers them is gap 4.
6. **Event schemas.** The `webhooks` section of `openapi.json` is empty; payloads are
   described only in prose pages, and the page on payment links writes `status` in two
   casings. *Assumption:* parse leniently, take only the event type and the id to ask Pey
   about (`transactionId`, `paymentLinkId`), believe nothing else in the payload, and
   acknowledge unknown event types with a 2xx. The events the fake Pey sends for a simulated
   payment are built from the same prose, so they prove nothing about Pey's real payloads
   beyond those two ids.
7. **Failed or rejected charges.** There is no event, and no transaction status, for a push
   request the buyer rejects, a phone not enrolled in CoDi, or an expired QR. Transactions
   are only `PENDING` or `PAID`. *Assumption:* a charge stays pending until our own expiry
   marks it expired; the payment page lets the buyer switch method meanwhile.

## Matching a payment to a charge

8. **Meaning of `payableId`.** `GET /transaction/{id}` returns `payableType` and `payableId`,
   but the docs do not say what `payableId` holds for each type (the QR's IDC? the link id?).
   *Assumption:* a payment is matched on our `charge_id`, `store_id` and instrument number
   in `metadata.externalMetadata`, and on the ids Pey gave us when the instrument was
   created. A push payment must be the transaction `POST /codi/pn` returned. A QR payment
   whose `payableId` is the QR's id is accepted; when it is anything else, the payment must
   appear in `GET /transaction/codi/qr/{id}` for that QR. A payment listed by a payment link
   belongs to that link. `payableId` alone never refuses a payment.
9. **Which amount to compare.** `amount` is the total including tip and payer fee;
   `amountBreakdown.base` is the base. Whether a payer fee can ever apply to a CoDi payment
   is not stated. *Assumption:* compare `amountBreakdown.base`, falling back to `amount`
   when the breakdown is missing; anything else is `amount_mismatch` and needs the merchant.
10. **Amount precision.** Only "update payment link" documents rounding (half-up to two
    decimals). *Assumption:* always send exactly two decimals and compare in centavos.

## Things Pey cannot undo

11. **No cancel, void or refund.** A QR, push request or payment link cannot be cancelled
    through the API, and no refund endpoint exists. A QR can be paid more than once until it
    expires, and a payment link never expires. So money can arrive twice for the same order,
    or for a charge that already expired. *Decision (owner, 2026-12-04):* duplicate charges
    are not acceptable and an expired charge is discarded; the buyer starts over with a new
    order. The backend therefore creates one charge per order and asks Pey for each
    instrument once ([charges.md](charges.md)), and gives every instrument Pey's minimum
    life. A charge is expired only after Pey was asked whether it was paid, and what Pey
    still allows (a QR paid twice, a link paid late) is recorded as an extra payment and
    never applied to an order ([payment-confirmation.md](payment-confirmation.md)). The
    merchant is told, and any refund is manual, outside the plugin.
12. **Payment links accept cards.** If the store's key also has a card account, the buyer
    can pay a link by card, and a fee may be added on top. No parameter restricts a link to
    CoDi. *Decision (owner, 2026-12-04):* because of this and of gap 11, the payment link
    method is off unless the merchant turns it on in the plugin's settings, where both
    caveats are spelled out.

## Limits and formats

13. **`concept` on push and links.** The 40-character limit is documented for QR only, and
    allowed characters are not specified. *Assumption:* at most 40 characters, printable
    ASCII, for QR and push (links have no concept). Store text is transliterated first
    (`normalize_concept`: "Café Ñandú" becomes "Cafe Nandu").
14. **Signature headers and timestamp tolerance.** The docs name `webhook-id` and
    `webhook-signature` and say Pey follows Standard Webhooks, which also sends and signs
    `webhook-timestamp`; the tolerance is not documented. *Assumption:* all three headers
    are required and the timestamp must be within the Standard Webhooks default of five
    minutes. If Pey sends no timestamp, every webhook is refused and payments are confirmed
    by polling alone, a minute later.
15. **Response schemas mark nothing as required.** Every field of every response is optional
    in `openapi.json`, and one error example has a null `requestId` where the schema says
    string. *Assumption:* the client requires only the fields the backend acts on (ids, the
    QR string, the link URL, a transaction's status and amount), tolerates the absence of the
    rest, and treats a present field of the wrong type as a protocol error. A payment link
    URL that is not HTTPS is refused.
16. **Outcome of a failed POST.** With no idempotency keys and no way to look up a QR, a
    push request or a link by our own reference, a POST that times out or returns a 5xx may
    or may not have created the resource. *Assumption:* it is never retried. The instrument
    is recorded as `pey_outcome_unknown`, and because every instrument carries our
    `charge_id` in `metadata`, a payment that still arrives for it can be matched. A push
    request in that state may be on the buyer's phone, so no second push is sent until it
    would have expired.

## Testing

17. **No sandbox.** A test environment is "coming soon". The automated suites run against
    `FakePeyClient`, and contract tests hold both the client and the fake to a snapshot of
    `openapi.json` (`backend/tests/contract/`); the real-money check ($1 MXN on the demo
    store) is manual. `make pey-spec-diff` shows whether Pey has published a newer spec.
    Locally, payments are simulated at the fake (`make simulate-payment`, `make e2e`), and
    `make real-mode` points the local backend at Pey for a payment made by hand
    ([local-development.md](local-development.md)).

## Where each assumption is in the code

Every `TODO(pey-docs)` marker, by the entry it belongs to. The entries not listed here
(4, 5, 7, 9 to 12, 15 to 17) shaped the design as a whole and have no single line to
point at; the pages they link to describe what was built for them.

A test (`backend/tests/test_documentation.py`) fails when a marker in the code under
`backend/`, `plugin/`, `infra/`, `docker/` or `e2e/` (tests aside) has no entry in this
table, or the table names a file that has no such marker.

| Entry | The question for Pey | Marked in |
| --- | --- | --- |
| 1 | What does the API answer to an invalid or revoked key? | `backend/src/pey_client/client.py`, `backend/src/pey_client/fake.py` |
| 2 | What does an API key look like, and can a key be inspected? | `backend/src/cobro_inmediato/handlers/stores.py` |
| 3 | What are the rate limits, and is `Retry-After` sent? | `backend/src/pey_client/client.py` |
| 6 | What is the schema of each webhook event? | `backend/src/pey_client/fake.py` |
| 8 | What does `payableId` hold for each `payableType`? | `backend/src/cobro_inmediato/confirmation.py`, `backend/src/pey_client/fake.py` |
| 13 | What are the limit and the allowed characters of `concept`, for QR and for push? | `backend/src/pey_client/_validation.py` |
| 14 | Is `webhook-timestamp` sent and signed, and with what tolerance? | `backend/src/cobro_inmediato/handlers/pey_webhooks.py` |
