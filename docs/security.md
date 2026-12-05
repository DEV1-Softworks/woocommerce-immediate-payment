# Security

What this system protects, how, and where the proof is. For whoever reviews it before
running it with real merchants, and for whoever changes it afterwards. The rules a change
must keep are in [`.claude/rules/security.md`](../.claude/rules/security.md); this page
explains them and says what they do not cover.

- [What is protected](#what-is-protected)
- [What each secret is worth to a thief](#what-each-secret-is-worth-to-a-thief)
- [The eight rules](#the-eight-rules)
- [Personal data](#personal-data)
- [The AWS side](#the-aws-side)
- [The build](#the-build)
- [What this does not protect against](#what-this-does-not-protect-against)
- [Reporting a vulnerability](#reporting-a-vulnerability)

## What is protected

1. **Each merchant's Pey credentials.** A Pey API key has no scopes: whoever holds it can
   create charges in that merchant's account and read every payment made to it.
2. **The truth of an order.** No charge is marked paid without a payment of its amount,
   confirmed with Pey under the store's own key, and no buyer is given two things to pay
   for one order.
3. **Each store from the others.** One backend serves many stores.
4. **The payer.** Pey's answers carry the payer's name, bank and CLABE. The backend needs
   none of it.

## What each secret is worth to a thief

| Secret | Lives | With it, a thief can | And cannot |
| --- | --- | --- | --- |
| A store's Pey API key | Encrypted in DynamoDB; in the memory of one Lambda call | Act as the merchant at Pey | Be anyone who reads the table or the logs: it is in neither in the clear |
| A store's Pey webhook secret | The same | Send the backend a webhook that verifies | Mark anything paid. The backend then asks Pey, and Pey knows of no such payment |
| A store's `store_secret` | Encrypted in DynamoDB; in the store's WordPress (an option, or `wp-config.php`) | Create and read charges of that one store, which are paid into the merchant's own Pey account. Lock the store out. Replace its Pey webhook secret, which makes the backend refuse Pey's webhooks and accept the thief's; payments are then confirmed about a minute later, by the sweeper | Change the store's Pey API key, and so where its buyers' money goes: no signed route takes one. Change where the store is notified. Touch another store. Read the store's Pey key: no route returns it |
| A store's `notify_secret` | The same | Send the store a notification that verifies. Knowing an order's charge id and the hash of its key as well, add a note about an extra payment to that order | Change an order's status. The plugin reads the charge from the backend with its own signed request and follows that |
| An onboarding code | The operator's terminal, once; the merchant's hands. A hash in DynamoDB for 72 hours | Connect a store in the merchant's place, with the thief's own Pey account. Tell that the code is valid, by trying it with a key Pey rejects | Use it twice, or after the merchant did. Guess one: it has 256 random bits |
| An order key (WooCommerce's) | The buyer's browser, the order's emails | See that order's payment page and its QR, as on any WooCommerce store, and have a CoDi request sent to any phone number: one at a time, five instruments for a charge at most | Read anything else. The plugin's routes answer a wrong key and a missing order alike |

Three things follow from the table.

- The damage of a broken-into WordPress site stops at that store, and its Pey key is not
  there to take.
- The two secrets that guard public doors (Pey's webhook secret, `notify_secret`) do not
  move money or an order by themselves.
- **A copy of what WordPress keeps cannot change where the money goes.** A store's Pey
  API key is set by a connect request and by nothing else, and a connect request needs
  an onboarding code that only the operator can issue. A copy of a store's database (a
  backup, an SQL injection that reads) holds `store_secret`, and that is not enough: the
  one signed route that touches a Pey credential takes the webhook secret and refuses a
  body that carries a key (`test_a_signed_request_cannot_change_the_pey_api_key`,
  `test_the_route_that_took_a_pey_api_key_is_gone`). Until this was changed, that route
  took a key too. `store connected` with `reconnect` true, in the log of the `stores`
  function, records every change of a key. Whoever can write to the store's database is
  another matter: they can point the store at a backend of their own, as they can change
  anything else in the store. Keeping the store's secrets in `wp-config.php` instead of
  the database ([plugin.md](plugin.md#what-is-stored)) is still worth doing, for what
  `store_secret` can do.

## The eight rules

### 1. Pey credentials exist in three places only

In transit, in the request that sets it: the connect request, and for a webhook secret
rotated in Pey the request that replaces it. In DynamoDB, as a KMS ciphertext bound to
its store and its purpose. In the memory of the one Lambda invocation that needs it.

- `CredentialVault` (`backend/src/cobro_inmediato/credentials.py`) is the only code that
  stores or reads one. It calls `kms:Encrypt` and `kms:Decrypt` directly, with an
  encryption context of `store_id` and `purpose`, and caches nothing.
- In the process a credential is a `Secret`, which prints as `Secret(********)`, and
  refuses to be copied or pickled. It is revealed inline at the one place it is used.
- Errors never chain the AWS or HTTP exception that caused them: those hold the request.
- The plugin posts the two credentials to the backend and keeps neither: no option, no
  transient, no order meta, no log, and they are not printed back into a form that failed.
- The CDK app never knows them: they are in no template, context, environment variable or
  output.

*Proof.* Every function that touches a credential has a test that captures its logs and
searches them for the secret: one in each of `tests/handlers/test_authorizer.py`,
`test_stores.py`, `test_charges.py`, `test_pey_webhooks.py`, `test_confirmer.py`,
`test_sweeper.py` and `test_notifier.py`. The vault's and the Pey client's own
(`tests/test_credentials.py`, `tests/pey_client/test_secrets.py`) do it with every logger
at `DEBUG`. All of these are under `backend/`. The
browser tests search WordPress's whole database for the two Pey credentials after
connecting (`e2e/tests/connection.spec.ts`). [credential-storage.md](credential-storage.md)
has the key policy and the break-glass role.

### 2. A POST to Pey is never retried, and an order is never charged twice

Pey has no idempotency keys and cannot cancel anything, so the guard is local.

- The Pey client retries `GET` only. Its transport has retries off, and it follows no
  redirect.
- An order is claimed with a conditional write before Pey is called. The intention to
  create an instrument is written before the call, the outcome after it. A request that
  finds the intention does not call Pey.
- A POST whose outcome is unknown is recorded as such and never sent again.
- An expired charge is closed for good.

*Proof.* `backend/tests/pey_client/test_responses.py` (a POST is never retried, a
redirect never followed), and `backend/tests/handlers/test_charges.py` with
`backend/tests/test_charges.py` (repeated, concurrent and half-finished requests).
[charges.md](charges.md) lists what Pey still allows.

### 3. Nothing is fulfilled on a webhook's word

A webhook from Pey yields an event type and an id. The backend then asks Pey with the
store's own key and requires three things: the transaction is `PAID`, it belongs to the
charge (the ids the backend attached when it created the instrument, and Pey's own record
of that instrument), and the amount is the charge's to the centavo.

The plugin applies the same rule one hop later: a notification makes it read the charge
from the backend, and the order follows that answer.

*Proof.* `backend/tests/test_confirmation.py`, `backend/tests/handlers/test_confirmer.py`,
the plugin's `tests/NotifyRouteTest.php` and `tests/NotificationsTest.php`, and the forged
webhook and the unsigned notification of `make smoke`. The browser tests deliver one
webhook twice and check that the order changed once (`e2e/tests/payments.spec.ts`).
[payment-confirmation.md](payment-confirmation.md), [notifications.md](notifications.md).

### 4. Verify, then parse

| Request | Verified by | Before it |
| --- | --- | --- |
| Store → backend | The authorizer: signature over method, path and the body's SHA-256, five-minute tolerance, request id unseen. Then the function: the body it received has that hash | Nothing is decoded, nothing is written |
| Pey → backend | `pey_webhooks`: signature over the raw body with that store's Pey webhook secret, five-minute tolerance | The body is not parsed |
| Backend → store | The plugin, at `rest_pre_dispatch`: signature over the raw body with `notify_secret`, five-minute tolerance | WordPress has not decoded the body |

Each is deduplicated: request ids for ten minutes (longer than the tolerance), Pey's
`webhook-id` for 72 hours, and notifications by what is recorded on the order, which has
no expiry. Signatures are compared in constant time. The request id of a store is
recorded only after its signature verified, so an unauthenticated caller cannot make the
backend write.

The store's request is checked in two halves because an API Gateway authorizer never
sees a body ([store-api.md](store-api.md#why-the-body-is-signed-through-its-hash)). A test
vector, `backend/tests/vectors/store-request.json`, holds both implementations (Python
and PHP) to the same bytes.

`POST /v1/stores/connect` is the one unsigned route that does anything
(`GET /v1/health` answers "ok" to anyone). Its credential is the onboarding code: 256
random bits, single use, 72 hours at most, stored as a hash. A malformed, unknown,
expired or used code all get the same 403. A valid code sent with a key Pey rejects gets
a 422 and is not spent, so that a merchant who mistyped the key can try again; whoever
holds a code can therefore tell that it is valid.

### 5. Personal data is masked

A buyer's phone number is used once, to send the push request. The backend stores and
shows its last four digits; the plugin stores none of it. A payer's name, bank and CLABE
are never read out of Pey's answers into a log, a queue or the table.

*Proof.* `backend/tests/handlers/test_confirmer.py` (nothing personal reaches the logs,
the queue or the table) and `backend/tests/pey_client/test_secrets.py`.

### 6. WordPress

- Every admin action checks `manage_woocommerce` and its own nonce before it reads
  anything.
- Input is sanitized, except credentials, which are taken exactly as pasted or refused.
  Output is escaped. The payment page builds what it shows as text nodes and uses no
  inline script.
- The two public routes for the payment page need the order key, compared in constant
  time; a wrong key and a missing order get the same 404.
- The notify route is public and takes nothing without a valid signature.
- The buyer's browser never learns the backend's address, the store's id or a secret.

*Proof.* PHPCS with the WordPress standard, PHPStan level 8 and WordPress's Plugin Check
run on every change. `tests/ConnectionActionsTest.php`, `tests/OrderMetaBoxTest.php` and
`tests/ChargeRoutesTest.php` cover the capability, the nonce and the order key. In a
real WordPress, `make smoke` tries to disconnect the store without the capability and
`e2e/tests/connection.spec.ts` posts the same action signed out; the other admin actions
are tried without them in the unit tests only.

### 7. Least privilege

Each Lambda function has its own role, limited to its item families by the prefix of the
partition key, to its queue, and to its own log group. No role has a `kms:` statement:
use of the key is granted in the key's policy, per function and per purpose, and the
policy gives the account itself no cryptographic action. The table in
[architecture.md](architecture.md#the-backend) is the whole of it.

*Proof.* `infra/tests/test_backend_stack.py` lists every function's permissions exactly,
and `infra/tests/test_credentials_key.py` the key policy.

### 8. Repository and supply chain

`.env` and `.env.*` are ignored by git (`.env.example` is not). gitleaks scans the whole
history on every pull request and on every push to `master` and `develop`. Every GitHub
Action is pinned to a commit. Dependencies install from lock files. Docker Compose on the
demo store and gitleaks in CI are checked against a checksum when they are downloaded,
and the QR library's checksum is recorded next to it. Docker images, WooCommerce and the
demo store's machine image are pinned by version or tag, not by digest. The repository
is public, so nothing in it is a secret, and CI needs none.

## Personal data

| Data | Whose | Where it is | For how long |
| --- | --- | --- | --- |
| Order number, amount, concept | The store's | The table (`CHARGE#`); all three are sent to Pey | Not deleted |
| Last four digits of a phone | The buyer's | The table, the payment page | Not deleted |
| The full phone number | The buyer's | Sent to Pey once, from memory | Not kept |
| Pey's transaction id, time paid, tracking key | The payment's | The table (`PAYMENT#`); the transaction id also on the order in WordPress | Not deleted |
| Payer's name, bank, CLABE | The payer's | Nowhere | - |
| Source addresses of requests | Stores, Pey | The API's access log | One month |

Charges and payments are never deleted by the backend: they are the record of what was
collected. Whoever operates it decides how long that record should live, and there is no
tool yet to remove a store's data.

## The AWS side

- **API:** throttled as a whole (50 requests a second, bursts of 100), an authorizer on
  every store route with its cache off, and bodies capped by the functions before they
  are parsed (8 KiB from a store, 256 KiB from Pey). The access log has no headers, query
  strings or bodies.
- **Table:** encrypted at rest, point-in-time recovery on, protected from deletion, kept
  when the stack is deleted.
- **Queues:** encrypted, and they refuse plain HTTP, as does the alarm topic. Messages
  hold ids, never a secret or a payer's data.
- **Key:** rotated yearly, kept when the stack is deleted, 30 days to undo a deletion.
- **Logs:** one month. Unexpected errors reach them as a class name and a line number,
  not as a traceback, because that could quote a request. A message is kept only for a
  few error classes of our own whose text cannot.
- **Outbound:** a store's address must be `https` when it connects. Before posting, the
  notifier resolves the host and refuses one that is not a public address, and it follows
  no redirect. The check and the request resolve the name separately, so this narrows
  where a store can point the backend; it is not a guarantee.
- **The demo store** takes traffic from CloudFront's addresses only (any distribution,
  not only ours), has no SSH, and keeps the instance's credentials out of the containers'
  reach
  ([deployment.md](deployment.md#how-the-demo-store-is-built)).

## The build

| Check | Where |
| --- | --- |
| ruff, `mypy --strict`, pytest | Backend and CDK app |
| PHP lint, PHPCS (WordPress), PHPStan level 8, PHPUnit, Plugin Check | Plugin |
| Contract tests against Pey's OpenAPI document | `backend/tests/contract/` |
| Template tests of IAM, the key policy, encryption | `infra/tests/` |
| The local stack from scratch, with a smoke test | CI, on every pull request |
| Browser tests against the fake Pey | CI, on every pull request |
| gitleaks | CI, whole history |

Nothing automated ever calls the real Pey. Unless the local backend uses the fake, the
browser tests abort, the script that connects the store does nothing, and the smoke test
skips every check that would connect a store or create a charge.

## What this does not protect against

- **An administrator of the AWS account.** Whoever can change the key's policy, replace a
  function's code or pass its role can reach every store's credentials. Those actions are
  in CloudTrail; nothing here prevents them.
- **A store's own administrator.** They hold the store's secrets and can do what the
  store can.
- **A stolen `store_secret`,** for what it is still worth: charges in the store's name,
  a locked-out store, a replaced webhook secret
  ([above](#what-each-secret-is-worth-to-a-thief)). It no longer changes the store's Pey
  API key.
- **A stolen onboarding code that was issued for an existing store.** It replaces that
  store's Pey API key. It is the operator's to keep: sent over a private channel, good
  for 72 hours at most, cancelled by a newer one.
- **CoDi requests to strangers.** Anyone on an order's payment page can have a request
  sent to any ten-digit number, and orders are free to place. The limits are one pending
  request and five instruments for each charge.
- **An order whose total changes after its charge exists.** The plugin checks the amount
  when it creates the charge, and completes the order when that charge is paid. An order
  edited in the admin afterwards is completed by a payment of the old total. A cart that
  changes at checkout makes a new order, so this takes an edit by hand or another plugin.
- **One store flooding the API.** The throttle is for the whole API, not for each store.
  A store that sends 50 requests a second starves the others.
- **Guessing at the connect route** is throttled only by that same limit, and the route
  tells a valid code from an invalid one. An onboarding code has 256 bits, so this is a
  matter of noise, not of risk.
- **A second payment whose webhook is lost.** The backend stops asking Pey about a charge
  once it is closed.
- **`store_secret` and `notify_secret` in the WordPress database,** unless the merchant
  moves them to `wp-config.php` ([plugin.md](plugin.md#what-is-stored)).
- **Pey itself.** A payment Pey reports as paid is taken as paid.
- **The demo store** as a production site: no backups, no web application firewall, no
  automatic operating-system updates.

Not done, and worth doing before many merchants depend on it: a review by someone who did
not write the code, and a penetration test.

## Reporting a vulnerability

Do not open a public issue. Report it privately to the repository's owners, through
GitHub's private vulnerability reporting if it is enabled on the repository (Security >
Report a vulnerability), and include what is needed to reproduce it. Never include a real
Pey API key or webhook secret in a report.
