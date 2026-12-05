# Security rules (non-negotiable)

These apply to every change in every component.

1. **Pey credentials.** The Pey API key and the Pey webhook secret exist only in the connect
   request in transit (a rotated webhook secret also in the request that replaces it),
   KMS-encrypted in DynamoDB (encryption context = `store_id` and `purpose`), and decrypted
   in Lambda memory for a single call. A store's API key changes only through connect. Read and write them only
   through `CredentialVault`, carry them as `Secret`, and never cache one. They never reach WordPress (options,
   transients, post or order meta, logs), nor logs, traces, metrics, error messages or CDK
   outputs. Tests must assert that the key never appears in captured logs.
2. **No POST retries to Pey, and no duplicate charges.** Pey has no idempotency keys and
   cannot cancel anything, so a retried POST is a second thing the buyer can pay.
   Idempotency is local: one charge per order and one POST per instrument, both guarded by
   DynamoDB conditional writes made before Pey is called. An unknown outcome is recorded,
   never retried. An expired charge is discarded, never reopened: the buyer starts over.
3. **Confirm before fulfilling.** A webhook payload alone never marks a charge paid. Call
   `GET /transaction/{id}` and check that the transaction belongs to the charge, that the
   amount matches and that its status is `PAID`.
4. **Verify, then parse.** Store → backend, Pey → backend and backend → plugin requests are all
   signed with Standard Webhooks. Check the signature over the raw body before decoding it,
   and dedup by `webhook-id` with a TTL. A store request is checked in two halves, because
   an API Gateway authorizer never sees the body: the authorizer verifies the signature
   over the method, the path and the body's SHA-256, and the function compares the body
   with that hash (`signed_body`) before parsing. `POST /v1/stores/connect` is the one
   unsigned route: its credential is the single-use onboarding code.
5. **Mask personal data.** Phone numbers and CLABEs are masked in logs and in the UI. Use the
   Powertools logger's redaction instead of hand-rolled filtering.
6. **WordPress.** Capability check and nonce on every admin action. Escape all output and
   sanitize all input (WPCS). Public status endpoints require the order key. No Pey secret in
   any option.
7. **Least privilege.** One IAM role per Lambda with only the actions and resources it needs.
   The KMS key policy names only the functions that encrypt or decrypt, per purpose, and
   gives the account no cryptographic action. No function role carries a `kms:` statement.
   People decrypt only through the break-glass role, whose every use notifies the alarm topic.
8. **Supply chain and repo.** `.env*` is gitignored, gitleaks runs in CI, every GitHub Action
   is pinned to a commit SHA, and dependencies are installed from lock files. The repository
   is public: treat anything committed as published.
