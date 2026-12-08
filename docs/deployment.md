# Deploying to AWS

`make deploy` puts two CloudFormation stacks in an AWS account:

| Stack | What it is |
| --- | --- |
| `CobroInmediatoBackend` | The product: the HTTP API, the Lambda functions, the table, the key that encrypts store credentials, the queues and the alarms. |
| `CobroInmediatoDemoStore` | A WooCommerce store with the plugin, to show the product working. Optional: the backend needs nothing from it. |

- [Before the first deployment](#before-the-first-deployment)
- [Deploying](#deploying)
- [Connecting the demo store](#connecting-the-demo-store)
- [What is deployed and what it costs](#what-is-deployed-and-what-it-costs)
- [How the demo store is built](#how-the-demo-store-is-built)
- [Operating the demo store](#operating-the-demo-store)
- [When the demo store fails to deploy](#when-the-demo-store-fails-to-deploy)
- [The demo store on a server of your own](#the-demo-store-on-a-server-of-your-own)
- [Deleting everything](#deleting-everything)
- [Changing how the store is provisioned](#changing-how-the-store-is-provisioned)

## Before the first deployment

You need Docker running (the Lambda packages are built in a container), Node.js 22+, uv,
and AWS credentials in your shell that may deploy CloudFormation stacks. The stacks name no
account and no region: they go wherever your credentials and `AWS_REGION` point.

```sh
make setup-infra     # the CDK app's dependencies and the pinned CDK CLI
make cdk-bootstrap   # once for each account and region: the CDK's own bucket and roles
```

Any region works that has Graviton instances (`t4g.small`) and Lambda on arm64. The CDK's
bucket must be the default one of `cdk bootstrap`: the demo store's instance reads its
release from there with S3 permissions alone, which a bucket encrypted with a key of your
own would not accept.

## Deploying

```sh
make deploy
```

The first run takes about 20 minutes, most of it CloudFront and the store installing
itself. The CDK asks before it creates IAM roles and security groups. When it finishes it
prints what to do next, with the real values: the backend URL, how to subscribe to the
alarms, the store's address, how to read its administrator's password, and how to issue an
onboarding code.

| Option | What it does |
| --- | --- |
| `STACKS=CobroInmediatoBackend` | Deploy one stack instead of both. |
| `CDK_ARGS="-c demoStore=false"` | Leave the demo store out of the app altogether. |
| `CDK_ARGS="-c demoStoreZone=2"` | Put the demo store's instance in the region's second availability zone instead of the first. |
| `CDK_ARGS="-c breakGlassPrincipals=<arn>,<arn>"` | Who may assume the role that decrypts store credentials by hand ([credential-storage.md](credential-storage.md)). |
| `CDK_ARGS="-c retainData=false"` | Delete the table and the key with the backend stack. Only for a throwaway deployment. |
| `CDK_ARGS="--profile <name>"` | Any other argument of the CDK CLI. |

A context value has to be given on every deployment that should keep it: a deployment
without `-c demoStore=false` adds the demo store, one without `-c retainData=false` goes
back to retaining the data, and one without `-c demoStoreZone=2` moves the store's
instance back to the first zone, which replaces it and wipes the store. To combine them:
`CDK_ARGS="-c demoStoreZone=2 --profile pey"`.

Deploying again is how everything is updated, the plugin in the demo store included.

## Connecting the demo store

A deployed demo store is a store like any merchant's: the plugin is active and not yet
connected. Connecting it takes a Pey account, because Pey has no test environment. Do it
with the account that should receive the demo's payments.

1. Issue an onboarding code. `make deploy` printed the command with your table's name:

   ```sh
   cd backend && uv run python scripts/issue_onboarding_code.py --table <TableName>
   ```

2. Read the administrator's password (the command is in the same output) and sign in at
   the `AdminUrl` as `admin`.
3. In **WooCommerce > Cobro Inmediato**, enter the backend URL (`ApiUrl`) and the code.
   The page shows a webhook URL: save it in Pey's portal for your API key. Then enter
   the API key and the webhook secret Pey reveals, and connect.
4. Buy the $1 product in the store and pay it from a banking app. The order becomes
   "processing" by itself within a few seconds.

**It is real money.** Pey cannot cancel a QR or refund a payment. The Pey API key and the
webhook secret pass through the store once, on their way to the backend, which keeps them
encrypted. They are never stored in WordPress or on the store's instance, and
CloudFormation never sees them.

## What is deployed and what it costs

Prices are approximate list prices in US dollars for `us-east-1`; check the current ones
before relying on them.

**Demo store, about 18 USD a month:**

| Resource | Cost a month |
| --- | --- |
| EC2 instance, `t4g.small` (2 vCPU, 2 GB), on demand | about 12, plus cents for CPU bursts if it is kept busy |
| Its disk, 20 GB gp3, encrypted | about 1.60 |
| Its public IPv4 address (an Elastic IP) | about 3.60 |
| Secrets Manager secret (the administrator's password) | 0.40 |
| CloudFront distribution | nothing at a demo's traffic (always-free allowance) |
| VPC, security group, launch template, SSM association, one small Lambda that runs during deployments | nothing |

Stopping the instance stops only the first line. The demo has to stay up until
2027-01-31: about 40 USD from the first deployment.

**Backend, about 2 USD a month when idle:**

| Resource | Cost |
| --- | --- |
| KMS key for store credentials | about 1 a month, plus 0.03 per 10,000 uses |
| 11 CloudWatch alarms | 0.10 each a month, 0.20 for the one on Pey, which reads two metrics (the first ten of an account are free) |
| 2 custom CloudWatch metrics | about 0.30 each for a month in which Pey was called (the first ten of an account are free) |
| DynamoDB table, on demand, with point-in-time recovery | by request and by GB stored |
| Lambda (8 functions), HTTP API, 4 SQS queues, SNS topic | by request; the sweeper runs every minute, 43,200 short runs a month |
| CloudWatch Logs, kept one month | by GB written |

## How the demo store is built

```
visitor ──https──► CloudFront ──http, port 80──► EC2 instance (Docker Compose)
                   (*.cloudfront.net)            ├─ wordpress  WordPress + WooCommerce + the plugin
                                                 ├─ db         MariaDB
                                                 ├─ cron       WordPress's scheduler, once a minute
                                                 └─ mailpit    catches every email the store sends
```

- **CloudFront** gives the store an https address without a domain or a certificate. It
  caches nothing.
- **The instance** runs Amazon Linux 2023 with the same containers as the local store
  ([local-development.md](local-development.md)), minus the backend. It has no SSH key, an
  empty launch script and no open port except 80, and port 80 only from CloudFront's
  addresses.
- **Provisioning** is a Systems Manager association (`AWS-RunShellScript`). CloudFormation
  hands the instance three archives from the CDK's bucket (the plugin, as
  `make plugin-dist` builds it; `docker/wordpress/`; `infra/demo_store/`) and runs
  [`provision.sh`](../infra/demo_store/provision.sh), which installs Docker, starts the
  containers, installs WordPress and WooCommerce with the script the local store uses, and
  finally asks the store for a page through CloudFront. The deployment waits for it: a
  stack that finished deploying has a store that answers. It runs again whenever a
  deployment changes any of the three archives.
- **The administrator's password** is generated by Secrets Manager. The script reads it on
  the instance for the first installation only. It is in no template, no output and no
  log.
- **The database password** is generated on the instance and never leaves it
  (`/opt/cobro-inmediato/env`, readable by root only).

What limits the damage if WordPress is broken into:

- The plugin's code and the store's settings are mounted read-only into the containers.
- The instance's AWS credentials are out of the containers' reach: instance metadata needs
  a session token and answers one network hop away, and a container is two away.
- Those credentials are narrow anyway: the Systems Manager agent's own actions, reading
  the one secret, and reading the three archives.
- The store holds no Pey credential, as every store.

What this stack is not: there is no backup, no second instance and no web application
firewall, the instance's packages are not updated automatically, and anyone who knew the
instance's address could put their own CloudFront distribution in front of it. It is a
demo with made-up products. A real store belongs on real WordPress hosting.

## Operating the demo store

Everything goes through Systems Manager (the AWS CLI with its Session Manager plugin).
`InstanceId` is an output of the stack.

```sh
aws ssm start-session --target <InstanceId>

sudo cobro-store ps                          # the containers
sudo cobro-store logs --tail 100 wordpress   # any Docker Compose command
sudo cobro-store wp cobro-inmediato status   # WP-CLI in the store
sudo less /var/log/cobro-inmediato-provision.log
```

The store sends no email to anyone: Mailpit keeps the last 500 messages. To read them,
forward its port and open http://localhost:8025:

```sh
aws ssm start-session --target <InstanceId> \
  --document-name AWS-StartPortForwardingSession \
  --parameters '{"portNumber":["8025"],"localPortNumber":["8025"]}'
```

Things to know:

- **Updating the plugin** is `make deploy` from the new code. The instance fetches the new
  release and replaces the WordPress containers, which takes the store away for a few
  seconds. Orders, settings and the connection are kept.
- **Everything the store holds is on the instance's disk**: orders, settings, and its
  connection to the backend. Nothing replaces the instance by accident: its image is
  chosen once, when it is launched, and later changes to its launch template (instance
  type, disk size) are deliberately not applied to it. To apply one, or to start over,
  delete the stack and deploy it again, then connect the new store with a code issued for
  the old one (`--store-id st_…`), so the webhook URL saved in Pey stays valid.
- **Changing the administrator's password** in WordPress does not update the secret. The
  secret holds the password the store was installed with.
- **Stopping the instance** to save money is safe: its address is kept, and the containers
  start again with it.
- WordPress updates itself within its minor version. WooCommerce stays at the version in
  [`compose.yml`](../infra/demo_store/compose.yml) until that file changes.

## When the demo store fails to deploy

If the instance itself is refused because its type "is not supported in your requested
Availability Zone", your account's first zone in that region is an old one: deploy with
`CDK_ARGS="-c demoStoreZone=2"`, and keep that argument on later deployments (without it
the instance moves back, which replaces it).

If `StoreProvisioning` fails, the script on the instance failed or did not finish in 30
minutes, and CloudFormation rolls the stack back. A first deployment that rolls back
deletes the instance and its log with it, so deploy again in a way that keeps both, and
read what the script printed:

```sh
make deploy STACKS=CobroInmediatoDemoStore CDK_ARGS=--no-rollback

aws ssm start-session --target <the instance's id, from the EC2 console>
sudo less /var/log/cobro-inmediato-provision.log
```

The start of the same output is in the Systems Manager console, under State Manager, in
the association's execution history. The script says which step it was at; the last one,
"Checking that the store answers", fails when CloudFront cannot reach the instance. If the
log does not exist, the script never ran: the instance did not register with Systems
Manager, or could not fetch the archives. After fixing the cause, `make deploy` again (or
`make destroy STACKS=CobroInmediatoDemoStore` first, to start clean).

## The demo store on a server of your own

The demo store stack costs about 18 USD a month. If you already run a server with
another site on it, the same store can live there instead and the stack can be left out.
**The backend does not change: it is still deployed with the CDK.** This is another home
for the optional demo store only, and it is not part of what `make deploy` does.

What the server needs:

- Docker Engine with the Compose plugin, `git`, `make` and `curl`, and memory to spare:
  the stack in AWS gives the store 2 GB of its own.
- A reverse proxy that already owns ports 80 and 443, ends HTTPS for the store's host name
  and runs in a container, so that it can join a Docker network (`shared-host`). It must
  pass the `Host` header unchanged.
- A DNS record for the store's host name that points to the server.

Deploy the backend alone, from your machine, and say so on every later deployment (a
deployment without the argument adds the demo store stack again):

```sh
make deploy CDK_ARGS="-c demoStore=false"
```

On the server, as a user who may use Docker, always the same one:

```sh
git clone https://github.com/DEV1-Softworks/woocommerce-immediate-payment.git
cd woocommerce-immediate-payment
make own-server-store SITE_URL=https://tienda.example.com
```

[`store.sh`](../docker/own-server/store.sh) copies the plugin and the store's files to
`~/cobro-store`, starts the containers of the demo store (the same
[`compose.yml`](../infra/demo_store/compose.yml), with
[two changes](../docker/own-server/compose.yml)), installs WordPress and WooCommerce with
the script the local store uses, and asks the store for a page. **The first run prints the
administrator's password, once.** Then:

1. Point the proxy at the store: the host name goes to `cobro-store:80` on the Docker
   network `shared-host`. The last lines of the output say so with your values.
2. Open the store's address and connect it, as in
   [Connecting the demo store](#connecting-the-demo-store).

How it differs from the store in AWS:

| | In AWS | On your server |
| --- | --- | --- |
| HTTPS | CloudFront, at an address of its own | Your proxy and your certificate |
| Reached through | Port 80, from CloudFront only | The Docker network; WordPress's port is published on `127.0.0.1:8081` only |
| Administrator's password | Secrets Manager | Printed once by the first run |
| Database password | `/opt/cobro-inmediato/env` | `~/cobro-store/env`, readable by that user only |
| Operated with | Systems Manager and `cobro-store` | SSH and `store.sh` |
| Updated by | `make deploy` | `git pull`, then `make own-server-store` |

Operating it, from the checkout:

```sh
bash docker/own-server/store.sh ps
bash docker/own-server/store.sh logs --tail 100 wordpress
bash docker/own-server/store.sh wp cobro-inmediato status
make own-server-store                        # after git pull: the plugin's new code
bash docker/own-server/store.sh down         # stop it; add --volumes to delete its data
```

- Running `make own-server-store` again with the same code restarts nothing. With new
  code it replaces the WordPress containers, which takes the store away for a few seconds.
- `COBRO_PROXY_NETWORK`, `COBRO_PROXY_ALIAS` and `COBRO_HTTP_PORT` change the network's
  name, the store's name on it and the local port. They are remembered, like the address.
- Mailpit listens on `127.0.0.1:8025` of the server: read it through an SSH tunnel
  (`ssh -L 8025:127.0.0.1:8025 <server>`).
- Everything the store holds is in two Docker volumes of the project
  `cobro-inmediato-demo`. Nothing backs them up.
- What the store in AWS has and this one has not: an instance of its own, a role that
  keeps AWS credentials away from the containers, and a firewall that only lets
  CloudFront in. Here the store shares a machine with the other site, and a WordPress that
  is broken into is on the same server as that site.

What was tried: CI starts the store this way from scratch on Ubuntu, reaches it by name on
the shared network as a proxy would, and runs the command again (the
`own-server-store` job). **Nobody has run it behind a real proxy with a real certificate
yet**, nor connected such a store to a deployed backend.

## Deleting everything

```sh
make destroy
```

- The demo store is deleted whole, with its orders and its administrator's password.
- **The backend's table and its encryption key are kept**, as is every store's connection
  with them: `make destroy` removes the stack around them. They keep costing what the
  table above says. To delete them too, deploy once with `CDK_ARGS="-c retainData=false"`
  before `make destroy`, or delete them by hand afterwards: the table has deletion
  protection on, and a key is deleted after a waiting period of 7 to 30 days.
- The webhook URL saved in Pey's portal points at nothing afterwards. Remove it there.

## Changing how the store is provisioned

A deployment is a slow way to find a mistake in a shell script, so the provisioning can be
rehearsed without AWS:

```sh
make rehearse-demo-store
```

It takes the association's commands from the synthesized template, packs the three
archives from your working tree, and runs the commands as root in an Amazon Linux 2023
container, with Docker running inside it. Docker, Docker Compose, the images, WordPress and
WooCommerce are real; the AWS CLI, systemd and swap are stand-ins
([`infra/rehearsal/`](../infra/rehearsal/)). It provisions a new instance, runs the same
release again (nothing may restart), switches to a second release (the plugin changes, the
orders stay) and checks the result each time. CI runs it on arm64, the instance's
architecture.

It proves the commands and `provision.sh`. It does not prove the AWS resources around
them: the instance's role, the security group, CloudFront reaching the instance. Those are
covered by the template tests (`make test-infra`) and, in the end, by a deployment.
