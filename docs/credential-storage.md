# How store credentials are stored

Each store hands the backend two secrets when it connects: its Pey API key and its Pey
webhook secret. This page describes where they live from then on, who can read them, and
what an operator has to know to keep them safe.

## Where a credential exists

| Place | Form |
| --- | --- |
| The connect request, in transit | Plaintext over TLS, once |
| DynamoDB | A KMS ciphertext, in the item `STORE#<store_id>` / `CREDENTIAL#<purpose>` |
| The memory of one Lambda invocation | Plaintext, for the call that needs it |

Nowhere else: not in WordPress, not in logs, traces, metrics or error messages, not in
environment variables and not in CDK outputs.

## How it is encrypted

The backend sends the secret to `kms:Encrypt` and stores what comes back. Reading it is one
`kms:Decrypt`. There is no data key, no cache and no cryptographic code of our own: a Pey
credential is far below the 4 KB that KMS encrypts directly, and going through KMS on every
use means every use is a CloudTrail record.

Every call carries an **encryption context** of exactly two pairs:

```json
{ "store_id": "<the store>", "purpose": "pey_api_key" }
```

`purpose` is `pey_api_key` or `pey_webhook_secret`; the list lives in
`backend/src/cobro_inmediato/deployment.json`. KMS only decrypts when the context matches
the one used to encrypt, so a ciphertext copied into another store's item, or into the slot
of the other credential, is useless there. Decryption also names the key, so a ciphertext
made under any other key is refused.

The code is `backend/src/cobro_inmediato/credentials.py` (`CredentialVault`). Inside the
process a secret travels wrapped in `Secret`, which prints as `Secret(********)` everywhere
and refuses to be pickled or copied.

## Who can read a credential

The KMS key policy (`infra/stacks/credentials_key.py`) decides, and nothing else does:

- **The AWS account** may administer the key (describe it, rotate it, change its policy,
  schedule its deletion) and may not use it. Because the policy gives the account no
  cryptographic action, no IAM policy can grant one either: an administrator's
  `AdministratorAccess` does not decrypt a credential.
- **Each Lambda function that needs the key** is named in the policy by its role, with one
  statement per action, limited to the purposes it handles and to the encryption context
  above. A function that verifies Pey webhooks can be allowed to decrypt webhook secrets
  without being able to decrypt API keys.
- `kms:CreateGrant` is given to nobody, so access cannot be handed on through grants.

Right now the policy names no function: the endpoints that store and use credentials arrive
with the next features, each adding its own line (`credentials_key.allow(...)`) to
`infra/stacks/backend_stack.py`.

This is not a wall against the account's own administrators. Someone who can change the key
policy, replace the code of a named function, or assume its role can reach the credentials.
All three are administrative actions that CloudTrail records; keep the permissions
`kms:PutKeyPolicy`, `lambda:UpdateFunctionCode` and `iam:PassRole` for the deployment role
only, and alert on `PutKeyPolicy` for this key.

## Operating the key

- **Rotation** is automatic and yearly. KMS keeps the old key material, so existing
  ciphertexts keep decrypting; nothing has to be re-encrypted.
- **Deleting the key destroys every store's credentials.** The stack retains the key when it
  is deleted, and a scheduled deletion waits 30 days, during which
  `aws kms cancel-key-deletion` undoes it. After that, every store has to connect again.
- **Disabling the key** stops all charges and webhook confirmations until it is enabled
  again. Nothing is lost.
- **Auditing:** in CloudTrail, filter the `Decrypt` events of this key. Each one shows the
  function's role and the encryption context, that is, which store's which credential was
  read and when.
- **Cost:** one customer managed key (about 1 USD per month) plus the API calls, at 0.03 USD
  per 10,000 requests.

## What the backend does when it cannot read a credential

| Error | Meaning | What follows |
| --- | --- | --- |
| `CredentialNotFoundError` | The store never connected, or was disconnected | The store connects |
| `CredentialUnreadableError` | The ciphertext does not decrypt for this store and purpose: it was altered, copied from elsewhere, or made under another key | The store connects again; worth investigating |
| `CredentialServiceError` | KMS or DynamoDB failed or refused: throttling, an outage, a disabled key, a function the key policy does not name | Retry later, or fix the deployment |

None of these errors carries the secret, and the vault never chains the underlying AWS
exception to them, because that exception holds the request.

## Local development

`make up` starts [local-kms](https://github.com/nsmithuk/local-kms) next to DynamoDB Local.
The local backend creates a key there under the alias `alias/cobro-inmediato-local` and uses
it exactly as it would use the real one, encryption context included; `make smoke` checks a
round trip and that a ciphertext does not decrypt for another store. The emulator has no key
policies, so who may use the key is covered by the CDK template tests
(`infra/tests/test_credentials_key.py`), not by the local stack.

The emulator's keys live in a Docker volume. `make reset` deletes it together with the
table, which is the local equivalent of losing the key.
