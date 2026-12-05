# Operations runbook

For whoever runs the backend: what to do after deploying it, how to bring a store on, and
what to do when an alarm arrives. It assumes the AWS CLI v2 with credentials for the
account, and a checkout of this repository.

- [What you run](#what-you-run)
- [Deploying and updating](#deploying-and-updating)
- [Once, after the first deployment](#once-after-the-first-deployment)
- [Stores](#stores)
- [Rotating secrets](#rotating-secrets)
- [Alarms](#alarms)
- [Reading the logs](#reading-the-logs)
- [Looking up an order or a charge](#looking-up-an-order-or-a-charge)
- [Dead-letter queues](#dead-letter-queues)
- [When things go wrong](#when-things-go-wrong)
- [Routine](#routine)

**No command on this page prints a credential,** except the break-glass procedure, which
exists for that and announces itself ([credential-storage.md](credential-storage.md)).

## What you run

One CloudFormation stack, `CobroInmediatoBackend`, and optionally the demo store
([deployment.md](deployment.md)). The stack's outputs are what the commands below need:

| Output | What it is |
| --- | --- |
| `ApiUrl` | The backend URL that merchants enter in the plugin |
| `TableName` | The DynamoDB table |
| `AlarmTopicArn` | The SNS topic every alarm notifies |
| `ConfirmationsDeadLettersUrl`, `NotificationsDeadLettersUrl` | The two dead-letter queues |
| `BreakGlassRoleArn` | The role a person assumes to decrypt a credential by hand |

```sh
aws cloudformation describe-stacks --stack-name CobroInmediatoBackend \
  --query 'Stacks[0].Outputs[].[OutputKey,OutputValue]' --output table
```

In the commands below, `<TableName>` and the like stand for those values.

## Deploying and updating

```sh
make deploy                               # both stacks
make deploy STACKS=CobroInmediatoBackend  # the backend alone
```

[deployment.md](deployment.md) has the prerequisites, the options and the costs. Things to
know before deploying over a running backend:

- **A deployment does not interrupt payments.** Lambda swaps each function's code between
  two requests. A charge that was open stays open; its webhook and its expiry are handled
  by the new code.
- **Context options are not remembered.** Give `-c breakGlassPrincipals=…` (and
  `-c demoStoreZone=2`, if you use it) on every deployment, or the stack goes back to the
  default ([deployment.md](deployment.md#deploying)).
- **Going back** is deploying the previous version: `git checkout <tag> && make deploy`.
  The table is not changed by a deployment, so there is nothing to migrate back.
- **Check it afterwards:**

  ```sh
  curl -sS <ApiUrl>/v1/health    # {"status":"ok"}
  ```

  and, on a connected store, **WooCommerce > Cobro Inmediato** shows whether the backend
  accepts that store's requests (`wp cobro-inmediato status` from a shell).

## Once, after the first deployment

1. **Subscribe to the alarms**, and confirm the email AWS sends. Until someone does,
   every alarm on this page goes nowhere.

   ```sh
   aws sns subscribe --topic-arn <AlarmTopicArn> \
     --protocol email --notification-endpoint <your address>
   ```

2. **Check that CloudTrail records management events** in the stack's region. The
   notice that someone used the break-glass role is built from those events; without a
   trail the role works and nobody is told.
3. **Name who may break glass:** deploy with
   `CDK_ARGS="-c breakGlassPrincipals=<arn>,<arn>"`. Without it, any principal of the
   account that IAM allows to assume the role can decrypt store credentials.
4. **Keep three permissions for the deployment role alone:** `kms:PutKeyPolicy` on the
   store-credentials key, `lambda:UpdateFunctionCode` and `iam:PassRole`. Whoever has one
   of them can reach the credentials ([security.md](security.md#what-this-does-not-protect-against)).

## Stores

### Bringing a store on

```sh
cd backend
uv run python scripts/issue_onboarding_code.py --table <TableName>
```

```text
Store id:         st_0123456789abcdef01234567
Onboarding code:  st_0123456789abcdef01234567.kJ3…
Valid until:      2026-12-11T18:00:00+00:00, for one connect
```

Send the merchant two things over a private channel: the backend URL (`ApiUrl`) and the
code. The code is shown once, works for one connect and lasts 72 hours (`--hours` for
less). Only a hash of it is stored: a lost code is replaced by issuing another.

The merchant does the rest in **WooCommerce > Cobro Inmediato**
([plugin.md](plugin.md#connecting-a-store)): the page shows the webhook URL to save in
Pey's portal, and takes their API key and the webhook secret Pey reveals. Tell them:

- The Pey API key must be one that no other integration uses. Pey allows one webhook URL
  for each key.
- The store's address must be public and `https`, and must answer without redirecting.
- "Hold stock" in WooCommerce should be 30 minutes or more.

`store connected` in the log of the `stores` function says it worked, with the store's id.

### Connecting a store again

A store that lost its secrets (a restored database, a new site), or whose credentials no
longer decrypt, connects again with a code issued for it:

```sh
uv run python scripts/issue_onboarding_code.py --table <TableName> --store-id st_…
```

It keeps its id, so the webhook URL saved in Pey stays valid, and its charges stay its
own. Its Pey credentials and both of its secrets are replaced. A newer code for the same
store cancels the older one.

### Listing the stores

There is no command for it. This reads the whole table, which costs by its size:

```sh
aws dynamodb scan --table-name <TableName> \
  --filter-expression 'sk = :sk' --expression-attribute-values '{":sk":{"S":"STORE"}}' \
  --projection-expression 'pk, #s, site_url, connected_at' \
  --expression-attribute-names '{"#s":"status"}'
```

### Stopping a store

There is no command for this either. A store is served only while its `status` is
`active`, so changing it by hand stops the store: its requests are refused with a 403, its
webhooks with a 404, and its notifications are dropped.

```sh
aws dynamodb update-item --table-name <TableName> \
  --key '{"pk":{"S":"STORE#<store_id>"},"sk":{"S":"STORE"}}' \
  --update-expression 'SET #s = :s' --condition-expression 'attribute_exists(pk)' \
  --expression-attribute-names '{"#s":"status"}' \
  --expression-attribute-values '{":s":{"S":"suspended"}}'
```

Connecting again makes a store `active`, so a code issued for it and not yet used would
undo the stop. Delete it too:

```sh
aws dynamodb delete-item --table-name <TableName> \
  --key '{"pk":{"S":"ONBOARDING#<store_id>"},"sk":{"S":"ONBOARDING"}}'
```

Charges that were open are still settled by the sweeper, but the store is not told: its
notifications are dropped, not kept (`notification dropped` in the notifier's log). A
store that is made `active` again learns of them through the plugin's own scheduled
check. Setting the status back to `active` undoes the stop. The refusals are covered by
the backend's tests; the commands themselves have not been used against a deployed
backend.

## Rotating secrets

| Secret | Who rotates it | How |
| --- | --- | --- |
| A store's Pey API key | You and the merchant | The merchant creates a new key in Pey's portal and saves the same webhook URL for it. You issue a code with `--store-id`. The merchant uses **Connect again** on the plugin's page, with the code, the new key and the webhook secret Pey shows for it. The backend checks the new key with Pey before keeping it. The store's two secrets are replaced too. |
| A store's Pey webhook secret | The merchant | Rotates it in Pey's portal, then **Replace the Pey webhook secret** on the plugin's page. Until then Pey's webhooks are refused and payments are confirmed by the sweeper, about a minute later. |
| A store's `store_secret` and `notify_secret` | You and the merchant | Issue a code with `--store-id`; the merchant uses **Connect again**. The API also has `POST /v1/stores/{store_id}/rotate-secret`, which the plugin does not call yet. |
| The KMS key's material | AWS | Every year, by itself. Nothing is re-encrypted. |
| The demo store's administrator password | Whoever administers that store | In WordPress. The secret in Secrets Manager keeps the password the store was installed with. |

**Replace a Pey API key when no order of the store is waiting to be paid.** Pey answers a
key about its own transactions only, so a charge created with the old key cannot be
confirmed with the new one: it expires unpaid in the backend even if the buyer paid. A
charge lives six minutes, and up to about 26 when the buyer keeps switching method. If a
key had to be replaced at once, the merchant compares the orders of that half hour with
their Pey account. The order of the steps is: create the new key in Pey, connect again
with it, then delete the old key in Pey.

**Why a new key needs you.** The key decides whose Pey account a store's buyers pay into.
If the store could change it with its own signature, a copy of its WordPress database
would be enough to send its payments elsewhere. So no signed request takes a key, and a
merchant who asks for a code for an existing store is asking for exactly that power:
check that the request comes from the merchant before issuing one.

The backend itself has no secret of its own to rotate: no API key, no shared password, no
environment variable holding one.

## Alarms

Every alarm notifies `AlarmTopicArn` when it starts, not when it ends. The stack has
eleven, and one notice that is not an alarm.

| Alarm | Means | Do |
| --- | --- | --- |
| "The `<name>` function failed at least once in 5 minutes" (eight, one for each function) | The function raised an error it did not expect, or ran out of time | Read that function's log: [reading the logs](#reading-the-logs). The line names the class of the error and the line of code, never the request. |
| "Pey is failing: more than half of the requests to it got a 5xx or no answer for 10 minutes" (`PeyFailuresAlarm`) | Pey itself is down or not answering, for every store | [Pey is down, slow or limiting](#pey-is-down-slow-or-limiting). Nothing to fix in the backend |
| "A message of the confirmations queue could not be dealt with and was set aside" (`ConfirmationsDeadLettersAlarm`) | Work started by a Pey webhook was given up after 8 tries. It rings about an hour after the webhook | The sweeper has normally settled the charge meanwhile. [Dead-letter queues](#dead-letter-queues). |
| "A message of the notifications queue could not be dealt with and was set aside" (`NotificationsDeadLettersAlarm`) | A store did not take a notification in 12 tries. It rings about two hours after the first | The order is not lost: the plugin asks on its own schedule. Find out why the store does not answer. [Dead-letter queues](#dead-letter-queues). |
| "The break-glass role for store credentials was used" | A person assumed the role, or decrypted with it | If nobody did it on purpose: [a credential may have been read](#a-credential-may-have-been-read). |

An alarm's own name is generated by CloudFormation and contains the name in brackets;
the sentence in quotes is its description, which the notice carries. A dead-letter alarm
stays on while its queue holds a message: it ends when the queue is replayed or emptied.

What each function's alarm usually means:

| Function | A failure there | Money at risk? |
| --- | --- | --- |
| `authorizer` | Stores get a 500 from API Gateway on every signed request | No. Charges cannot be created or read; buyers are told the payment service could not be reached |
| `stores` | A connect or a credential change failed | No |
| `charges` | A charge could not be created or read | No new charges. A charge left half-created is written off after a minute, never sent again |
| `pey_webhooks` | A webhook was answered with a 500 | No. The sweeper finds the payment within a minute |
| `confirmer` | Not from a bad message (those are retried and logged): the function itself is broken | No. The sweeper covers it |
| `sweeper` | One run failed; the next is a minute away | Only if it keeps failing: charges stop expiring, and lost webhooks stop being recovered |
| `notifier` | The function itself is broken | No. The plugin's own checks cover it |
| `status` | The health check failed | No |

**How the alarm on Pey works.** Each time a function asks Pey for something, it
publishes two CloudWatch metrics in the namespace `CobroInmediato`, under the dimension
`service` = `pey_client`: `PeyAttempts`, always 1, and `PeyFailures`, 1 when the attempt
got a 5xx or no answer at all and 0 otherwise. A try of a request that is tried again
counts as an attempt of its own. A refusal (a 4xx, a 429 included) is Pey answering, and
is not a failure. The alarm rings when more than half of the attempts failed in two
five-minute periods in a row. A period with fewer than five attempts counts as healthy, so one
timeout on a quiet night rings nothing, and neither does an outage while no charge is
open: nobody is asking, so nobody can tell. Things it does not see: Pey limiting the
backend (`CALL_LIMIT_REACHED`), one store's key being refused, and Pey being slow but
answering. Those are in the logs (`instrument not created`, `Pey <operation> -> 429`,
`store left for the next run`). The metrics name no store and no operation. The alarm
has never rung in a deployment: there has been none yet.

**Nothing rings when the sweeper falls behind.** A run reviews 300 open charges at most
and stops starting reviews when its time is nearly up. The only trace is its line
`sweep done`, whose counts include `out_of_time` and `unverified`: with a slow Pey and
many open charges, look there.

## Reading the logs

Each function writes to its own log group, kept for one month. The names are generated;
list them with:

```sh
aws logs describe-log-groups --log-group-name-prefix CobroInmediatoBackend \
  --query 'logGroups[].logGroupName' --output text
aws logs tail <log group> --since 1h --follow
```

No line has a credential, a request body, a full phone number or a CLABE. There are two
kinds of line to read, and a search has to allow for both:

- **What the functions say** is JSON, with `level`, `message` and a few fields:
  `store_id`, `charge_id`, `reason`, `problem`, `failure`.
- **What the Pey client and the Lambda runtime say** is plain text: the client's
  `Pey <operation> -> <status>` lines, and the line that follows a function's error
  alarm, `UnhandledError: <class> at <file>:<line>` or `Task timed out`. As far as the
  code shows, nothing turns these into JSON; this has not been looked at in a deployed
  function.

A third kind is not for reading: one JSON line with an `_aws` field for each attempt at
Pey, which CloudWatch turns into the metrics behind
[the alarm on Pey](#alarms). The Insights queries below leave them out. If one cannot be
written, the client says `Pey metrics could not be published (<class>)` in plain text and
carries on: the request to Pey is not affected.

In CloudWatch Logs Insights, on one or several of the groups, for the first kind:

```text
fields @timestamp, level, message, store_id, charge_id, reason, problem, failure
| filter level in ["WARNING", "ERROR"]
| sort @timestamp desc
| limit 100
```

To follow one store or one charge, replace the filter with `store_id = "st_…"` or
`charge_id = "ch_…"`. For the second kind:

```text
fields @timestamp, @message
| filter @message like /UnhandledError|Task timed out|Pey .* (->|got no response|could not be published)/
| sort @timestamp desc
| limit 100
```

| `message` | Function | Means |
| --- | --- | --- |
| `store request denied` | `authorizer` | A signed request was refused; `reason` says why. Occasional ones are noise. Many for one store: its clock is off by more than five minutes, or its secrets are not the backend's (connect again). At `ERROR`: the store's secret did not decrypt |
| `store connected` | `stores` | A store connected (`reconnect` says whether again) |
| `pey rejected the api key` | `stores` | A merchant typed a key Pey does not accept |
| `pey webhook secret replaced` | `stores` | A store replaced its Pey webhook secret with a signed request. Expected after the merchant rotated it in Pey. Unexpected, with that store's webhooks failing afterwards: its `store_secret` may be in other hands (issue a code and have it connect again) |
| `the store's pey api key cannot be read` | `charges` | The stored key did not decrypt: the store must connect again |
| `instrument not created` | `charges` | Pey did not create a QR, a request or a link; `failure` says why. `pey_key_rejected` is the first sign that a store's key stopped working, and `pey_unreachable` or `pey_outcome_unknown` for several stores that Pey is in trouble. At `ERROR` (`not_sent`) the fault is ours |
| `instrument abandoned while being created` | `charges` | The function died while at Pey. The instrument is written off, never sent again |
| `pey webhook refused` | `pey_webhooks` | `signature does not verify`, repeatedly for one store: the webhook secret it gave is not the one in Pey's portal. `unknown store`: Pey is calling a URL of a store that does not exist or was stopped |
| `payment recorded` | `confirmer`, `sweeper` | A payment was confirmed with Pey; `outcome` is `applied`, `amount_mismatch`, `duplicate` or `late` |
| `a paid transaction names a charge it does not belong to` | `confirmer`, `sweeper` | A transaction carried a charge's id and failed the other checks. It paid nothing here. Worth a look: it should not happen by accident |
| `pey does not know an instrument of a charge` | `sweeper` | Pey answered that a QR or a push request of an open charge does not exist under the store's key: the key was replaced while the charge was open. The charge will expire as any other, with no hint to the merchant. Compare that order with the Pey account |
| `charge expired without an answer from pey` | `sweeper` | Pey could not be asked about the charge for 24 hours; it was expired anyway. The merchant should check that order in Pey |
| `store left for the next run` | `sweeper` | The store's open charges could not be reviewed this minute; `problem` says why: Pey refused or limited the key, Pey failed three times in a row, or the key could not be decrypted. It appears only while the store has an open charge |
| `charge not reviewed` | `sweeper` | Pey failed for one charge; it is reviewed again next minute |
| `sweep done` | `sweeper` | One line a run, with how many charges it reviewed and how many it could not (`out_of_time`, `unverified`, `given_up`) |
| `message left on the queue` | `confirmer`, `notifier` | A message will be tried again. `problem` starting with `defect` is a fault in the code, with its class and line |
| `notification delivered` | `notifier` | The store answered 2xx |
| `notification dropped`, `confirmation dropped` | `notifier`, `confirmer` | Work that will not be tried again and reaches no dead-letter queue: the store is unknown or stopped, or has no secret or no key. `reason` says which |
| `Pey <operation> -> <status>` (plain text) | Any that calls Pey | Pey answered with an error; the line carries Pey's error type and request id, which is what Pey's support will ask for |
| `Pey <operation> got no response` (plain text) | Any that calls Pey | Pey did not answer at all: a timeout or a failed connection |

The API's access log has one line for each request: time, source address, route, status,
latency. No headers, no query string, no body.

## Looking up an order or a charge

A merchant asks about order 1001 of store `st_…`. The order's box in the WooCommerce
admin shows the charge id; without it, the order leads to it:

```sh
aws dynamodb get-item --table-name <TableName> \
  --key '{"pk":{"S":"ORDER#<store_id>#1001"},"sk":{"S":"ORDER"}}'
```

The charge, its instruments and every payment Pey confirmed for it:

```sh
aws dynamodb query --table-name <TableName> \
  --key-condition-expression 'pk = :pk' \
  --expression-attribute-values '{":pk":{"S":"CHARGE#<charge_id>"}}'
```

The item with `sk` = `CHARGE` holds the status ([charges.md](charges.md) explains each).
Each `PAYMENT#<transaction id>` item is one payment, with what it did: `applied` paid the
order; `duplicate` and `late` are money the merchant received and the order did not need.
Those ids are Pey's transaction ids: the merchant finds the same payments in their Pey
account, and any refund is made there. The backend cannot refund.

## Dead-letter queues

A message lands here when nothing could be done with it after every retry. It is kept for
14 days. No message holds a secret, a phone number or a CLABE.

**1. Look.** This reads without removing:

```sh
aws sqs receive-message --queue-url <ConfirmationsDeadLettersUrl> \
  --max-number-of-messages 10 --visibility-timeout 0
```

| Queue | A message is | It says |
| --- | --- | --- |
| Confirmations | `{"kind", "store_id", "id"}` | "Ask Pey about this transaction (or payment link) of this store" |
| Notifications | The store's id and the notification as the store receives it ([notifications.md](notifications.md)) | "Tell this store what happened to this charge" |

**2. Find out why it failed.** Search the consumer's log for `message left on the queue`
around the time of the alarm. The usual causes:

- Confirmations: the store's Pey key stopped working; Pey was down for most of an hour;
  Pey announced a payment and went on showing it as unpaid; the store's key could not be
  decrypted (`kms:Decrypt` in `problem`); a defect.
- Notifications: the store was down, answered with an error, or its address changed.

**3. Check what the message was about.** For a confirmation, look the charge up
([above](#looking-up-an-order-or-a-charge)). The sweeper asks Pey about every open charge
each minute, so the charge is normally settled already, and the message is only the
record of a webhook that lost the race.

**4. Replay, once the cause is gone.** This moves every message back to the queue it came
from, where it gets all its tries again:

```sh
ARN=$(aws sqs get-queue-attributes --queue-url <NotificationsDeadLettersUrl> \
  --attribute-names QueueArn --query Attributes.QueueArn --output text)
aws sqs start-message-move-task --source-arn "$ARN"
aws sqs list-message-move-tasks --source-arn "$ARN"     # until it says COMPLETED
```

Replaying is safe to repeat. A confirmation that finds its payment already recorded
changes no charge; it does send the store its notification once more, which the store
recognises. A notification the store already acted on is answered with a 200 and changes
nothing, even days later: the plugin keeps what it applied on the order itself.

**5. Or drop them,** when replaying cannot help (a store that is gone, a defect that a
replay would only hit again):

```sh
aws sqs purge-queue --queue-url <ConfirmationsDeadLettersUrl>
```

A message that fails again after a replay comes back to the dead-letter queue and raises
the alarm again.

## When things go wrong

### Pey is down, slow or limiting

Buyers are told at checkout that the payment service could not be reached, or on the
payment page that the way of paying could not be set up, and can try again. Nothing is
charged twice, because a failed POST is never sent again by the backend: trying again
asks Pey for a new instrument. Payments already made are confirmed when Pey answers:
the sweeper asks every minute, and a charge is not expired without an answer. There is
nothing to do in the backend. `Pey <operation> -> <status>` lines carry Pey's request ids
for their support.

"Pey is failing" rings ten to fifteen minutes into an outage, if anyone was buying. The
graph of `PeyFailures` over `PeyAttempts` (CloudWatch > Metrics > `CobroInmediato`) shows
when it started and when it ended. The alarm sends no notice when it ends.

### A store's Pey key stopped working

Its buyers cannot get a QR: `instrument not created` with `failure` = `pey_key_rejected`
in the log of `charges`, and `store left for the next run` in the sweeper's while a
charge of that store is still open. The merchant needs a new key and a code from you to
connect again with it ([rotating secrets](#rotating-secrets)).

Charges that were open under the old key are not confirmed by the new one, and how they
end depends on what Pey answers the new key about them:

- "No such QR or request" (a 404): the charge expires on its usual schedule, as if nobody
  had paid, and the order is cancelled with no hint. `pey does not know an instrument of
  a charge` is the only trace.
- A refusal (a 403, which is what Pey documents for a payment link of another account),
  or no usable answer: the charge stays open and is expired as `unverified` after 24
  hours, with a note on the order asking the merchant to check Pey.

Either way the merchant should compare the orders of that time with their Pey account.

### A merchant says an order was paid and is not marked paid

1. Look the charge up. If it is `paid`, the backend knows: the store did not hear. Ask
   the merchant to press **Check now** on the order, and see
   `NotificationsDeadLettersAlarm` and the store's address.
2. If the charge is `pending` or `expired`, and the merchant sees the money in Pey: the
   payment may have been made to something else (another QR of theirs), or after the
   charge expired. A `PAYMENT#` item with `late` says so. An expired charge is never
   reopened; the merchant fulfils the order by hand or refunds in Pey.
3. If it is `amount_mismatch`, the buyer paid another amount. The order is on hold for
   the merchant to decide.

### A merchant was paid twice for one order

Pey lets a QR be paid more than once until it expires. The second payment is recorded as
`duplicate`, the order gets a note, and the refund is the merchant's to make in Pey.
One limit: a second payment whose webhook never arrives is not seen by the backend.

### A credential may have been read

The break-glass notice arrived and nobody did it on purpose, or someone changed the key's
policy. Treat every store's Pey credentials as exposed:

1. In CloudTrail, find the `AssumeRole` and `Decrypt` events for the role and the key:
   who, from where, and which stores (the encryption context names each one).
2. Have the affected merchants create new API keys in Pey, issue each of them a
   `--store-id` code, and have them connect again with the new key
   ([rotating secrets](#rotating-secrets)). That replaces the stores' own secrets too.
   Then they delete the old keys in Pey.
3. Close the way in: the role's trust policy (`breakGlassPrincipals`), the key policy.

### The KMS key was disabled or scheduled for deletion

Everything stops, not only charges: the authorizer decrypts a store's secret on every
signed request, so every store request gets a 500, Pey's webhooks get a 500, and
confirmations and notifications wait on their queues. Search the logs for `kms:Decrypt`
and `CredentialServiceError`. Nothing is lost while the key exists.

```sh
aws kms describe-key --key-id alias/CobroInmediatoBackend/store-credentials
aws kms cancel-key-deletion --key-id <key id>     # within the 30-day waiting period
aws kms enable-key --key-id <key id>
```

A key that was deleted cannot be brought back, and there is no procedure for what
follows, because connecting a store encrypts with that same key. The stack would first
need a new key (its `StoreCredentialsKey` replaced by a deployment), and then every
store connects again with a `--store-id` code and gives its Pey credentials anew. This
has not been rehearsed. The 30-day waiting period is the protection: act within it.

### The table was damaged

Point-in-time recovery is on, for the last 35 days. DynamoDB restores into a **new**
table, and the stack keeps using its own, so recovery is a migration by hand: restore to
a new table, then copy back the items that were lost. This has not been rehearsed.

```sh
aws dynamodb restore-table-to-point-in-time --source-table-name <TableName> \
  --target-table-name <TableName>-restored --restore-date-time <ISO 8601 time>
```

Credentials restored this way still decrypt: they are bound to the key and the store, not
to the table.

### The demo store

[deployment.md](deployment.md#operating-the-demo-store) covers it.

## Routine

- **Monthly:** the bill, under the tag `project = cobro-inmediato`. An idle backend is
  about 2 USD a month; charges add Lambda, DynamoDB and KMS requests, all by use.
- **When Pey announces a change, and now and then:** `make pey-spec-diff` compares Pey's
  published API description with the copy the tests are written against.
- **Dependencies:** the lock files pin everything (`backend/uv.lock`, `infra/uv.lock`,
  `infra/package-lock.json`, `plugin/cobro-inmediato/composer.lock`,
  `e2e/package-lock.json`). Update one, run `make lint test`, deploy.
- **The demo store** is meant to stay up until 2027-01-31. After that,
  `make destroy STACKS=CobroInmediatoDemoStore` removes it and leaves the backend alone.
- **Taking the backend down for good:** [deployment.md](deployment.md#deleting-everything).
  The table and the key are kept on purpose; delete them by hand when no store needs
  them, and have the merchants remove the webhook URL in Pey.
