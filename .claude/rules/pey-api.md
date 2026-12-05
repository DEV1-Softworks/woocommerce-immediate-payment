# Pey API

Facts taken from https://docs.pey.mx (OpenAPI version `2026-10-20`, reviewed 2026-12-03). The
docs are the source of truth: re-read them when something here looks stale. Open questions
live in `docs/known-gaps.md`.

## Basics

- Base URL `https://api.pey.mx`. Production only; Pey recommends testing with real payments
  of small amounts ($0.01 MXN). Never run automated tests against it: use `FakePeyClient`.
- Auth is `Authorization: Bearer <api key>`, with no scopes. No idempotency keys exist, so a
  POST is never retried.
- Amounts are JSON numbers in pesos (`150.0`), not centavos. Ids are ULIDs, except the QR id.
- Errors: `{"error": {"message", "type", "requestId"}}`. Log `type` and `requestId` only
  (`requestId` can be null). `429 CALL_LIMIT_REACHED` can come back from any endpoint, `503`
  from the CoDi ones. No 401 is documented; some auth failures are a 400 `AUTH_ERROR`.

## Endpoints we use

- `POST /codi/qr` → 201 `{id, qrString}`. `id` is the Banxico IDC, the QR's identifier.
  `expiration` in seconds: 0 means never, otherwise ≥ 360; always send ≥ 360. `concept` is at
  most 40 characters, `numRef` 1 to 7 digits. Leave `generateImage` off (it slows the call)
  and render `qrString` client-side with error correction M. **A QR can be paid more than
  once until it expires.**
- `POST /codi/pn` → 200 `{transactionId, codiId}`. `phoneNumber` is 10 digits, `amount` is
  > 0 and ≤ 1,000,000, `expiration` ≥ 360 (default 360).
- `POST /payment-link/create` → 200 `{id, url}`. Requires `successUrl` and `backUrl`, both
  HTTPS. Has no expiration, and the buyer may pay by card if the key has a card account.
  Send `hasTip: false` and `isMultiplePayments: false`.
- `GET /transaction/{id}` → `status` is only `PENDING` or `PAID`. `amount` is the total
  including tip and fee: compare `amountBreakdown.base` with the charge. `payableType` is
  `API_CODI_QR`, `API_CODI_PN` or `PAYMENT_LINK`, and `payableId` names the paid resource
  (which id it holds is undocumented: a QR payment is checked against
  `GET /transaction/codi/qr/{id}` when `payableId` is not the QR's id).
  404 when the transaction belongs to another API key.
- `GET /transaction/api-key` lists the key's transactions, 80 per page. We use it to validate
  a key at connect time; its response holds payer CLABEs and must never be logged.
- `metadata` on QR, push and link accepts up to 50 scalar pairs. It comes back as strings
  under `metadata.externalMetadata` on transactions and webhooks. Use it to tie a payment to
  our `charge_id`.

## Webhooks

- Configured by hand in the Pey portal, per API key. **One API key has exactly one webhook
  URL**, and the `whsec_…` secret is shown only after that URL is saved. The secret can be
  rotated in the portal at any time.
- Onboarding order, because of the above: the onboarding code is `<store_id>.<secret>`, so
  the plugin derives the webhook URL from it without calling the backend; the administrator
  saves the URL in Pey, then enters the API key and the revealed secret; one connect request
  carries code, key and secret. Never split the credentials across requests, and never
  add an endpoint that tells whether an onboarding code is valid before connect.
- A new API key means a new webhook to save and a new secret, so a store changes its key
  the same way it connected: one connect request, with a code issued for that store.
- Signed with Standard Webhooks. `webhook-id` is the dedup key. The docs do not name
  `webhook-timestamp`; we require it, as the standard does (`docs/known-gaps.md`, gap 14).
- The payload is only a hint: take the event type and the id to ask Pey about, nothing else.
- `codi.qr.payment_received`: `amount`, `codiQrId`, `transactionId`, `concept`, `numRef`,
  `datePaid`, `apiKeyId`, `metadata`. One event per payment of the QR.
- `codi.pn.payment_received`: the same without `codiQrId`. Match it through `transactionId`,
  which `POST /codi/pn` returned when the charge was created.
- `payment_link.status_updated`: `paymentLinkId`, `status` (`PROCESSING`, `PARTIAL` or
  `PAID`), `clientReferenceId`, `remainingAmount`, `transactions[]`.
- `bank.account.updated` also exists; acknowledge it and ignore it.
- There is no event for a rejected or expired charge. Expiry is ours to track.
