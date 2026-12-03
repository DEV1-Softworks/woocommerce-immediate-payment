# Known gaps in the Pey API documentation

Points where https://docs.pey.mx (OpenAPI version `2026-10-20`) is silent or ambiguous, and
the defensive assumption the integration makes for each. In code, every such assumption is
marked `TODO(pey-docs)`.

This list was compiled from a full read of the docs on 2026-12-03, before implementation.
Each entry is revised when the feature that depends on it lands. An answer from Pey to any
question below lets us replace the assumption with the documented behaviour.

## Authentication and API keys

1. **Response for an invalid or revoked API key.** No endpoint documents a 401 or 403 for bad
   credentials. *Assumption:* any 401 or 403 means the key was rejected. The call is not
   retried and the store is flagged as needing to reconnect.
2. **No way to inspect a key.** No endpoint returns the key's own id, or whether it has a
   CoDi payment account. `GET /transaction/api-key` proves the key is live, nothing more.
   *Assumption:* connect validates with that call; a key without CoDi only shows up on the
   first charge (`INVALID_STATE`), which the store sees as a failed charge with a clear
   message. The `apiKeyId` is learned from the first verified webhook.
3. **Rate limits.** Every endpoint can return `429 CALL_LIMIT_REACHED` "for the current
   period", but the limit, the period and any `Retry-After` header are undocumented.
   *Assumption:* GETs back off and honour `Retry-After` when present; POSTs fail at once.

## Webhooks

4. **Delivery guarantees.** Retry schedule, number of attempts, timeout, ordering and the
   effect of a non-2xx response are undocumented. *Assumption:* deliveries can be late,
   repeated, reordered or lost. The backend acknowledges fast, dedups by `webhook-id`, and
   also polls Pey for charges that are still pending, so a lost webhook only delays an order.
5. **One webhook URL per API key.** The docs state this. A store must therefore give the
   plugin an API key that no other integration uses, or the other integration stops
   receiving events. The secret is shown only after the URL is saved in the portal.
6. **Event schemas.** The `webhooks` section of `openapi.json` is empty; payloads are
   described only in prose pages. *Assumption:* parse leniently, require only the fields we
   act on, ignore unknown event types with a 2xx.
7. **Failed or rejected charges.** There is no event, and no transaction status, for a push
   request the buyer rejects, a phone not enrolled in CoDi, or an expired QR. Transactions
   are only `PENDING` or `PAID`. *Assumption:* a charge stays pending until our own expiry
   marks it expired; the payment page lets the buyer switch method meanwhile.

## Matching a payment to a charge

8. **Meaning of `payableId`.** `GET /transaction/{id}` returns `payableType` and `payableId`,
   but the docs do not say what `payableId` holds for each type (the QR's IDC? the link id?).
   *Assumption:* match on the ids Pey gave us when the charge was created (`codiQrId`,
   push `transactionId`, `paymentLinkId`) and on our `charge_id` in
   `metadata.externalMetadata`; `payableId` is checked only as a consistency signal.
9. **Which amount to compare.** `amount` is the total including tip and payer fee;
   `amountBreakdown.base` is the base. Whether a payer fee can ever apply to a CoDi payment
   is not stated. *Assumption:* compare `amountBreakdown.base`, falling back to `amount`
   when the breakdown is missing; anything else is `amount_mismatch` and needs the merchant.
10. **Amount precision.** Only "update payment link" documents rounding (half-up to two
    decimals). *Assumption:* always send exactly two decimals and compare in centavos.

## Things Pey cannot undo

11. **No cancel, void or refund.** A QR, push request or payment link cannot be cancelled
    through the API, and no refund endpoint exists. A QR can be paid more than once until it
    expires, and a payment link never expires. So money can arrive for a charge we already
    expired or replaced, or twice for the same order. *Assumption:* such a payment is still
    confirmed and recorded, the order is put on hold with a note for the merchant, and any
    refund is manual, outside the plugin.
12. **Payment links accept cards.** If the store's key also has a card account, the buyer
    can pay a link by card, and a fee may be added on top. No parameter restricts a link to
    CoDi. *Assumption:* accepted as is and documented for merchants.

## Limits and formats

13. **`concept` on push and links.** The 40-character limit is documented for QR only, and
    allowed characters are not specified. *Assumption:* at most 40 characters, plain ASCII,
    for every method.
14. **Signature timestamp tolerance.** Not documented. *Assumption:* the Standard Webhooks
    default of five minutes.

## Testing

15. **No sandbox.** A test environment is "coming soon". The automated suites run against
    `FakePeyClient` and contract tests against a snapshot of `openapi.json`; the real-money
    check ($1 MXN on the demo store) is manual.
