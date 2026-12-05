"""Entry point: ``python -m local_adapter``. Configured through environment variables.

- ``LOCAL_API_HOST`` / ``LOCAL_API_PORT``: where to listen (default ``0.0.0.0:8787``).
- ``TABLE_NAME``: the DynamoDB table to create on start-up, if set.
- ``AWS_ENDPOINT_URL_DYNAMODB``: must point at DynamoDB Local whenever ``TABLE_NAME`` is set.
- ``CREDENTIALS_KEY_ID``: the alias of the KMS key to create on start-up, if set.
- ``AWS_ENDPOINT_URL_KMS``: must point at the local KMS whenever ``CREDENTIALS_KEY_ID`` is set.
- ``QUEUE_PREFIX``: if set, the queues of the deployment are created on start-up under this
  prefix, their consumers are fed from them and the scheduled functions run on their clock.
- ``AWS_ENDPOINT_URL_SQS``: must point at the local SQS whenever ``QUEUE_PREFIX`` is set.
- ``PEY_MODE``: with ``fake``, the adapter also serves ``/_fake-pey``, where a developer
  plays the payer (``local_adapter.fake_pey``). With the real Pey those paths do not exist.
- ``FAKE_PEY_STATE_FILE``: where the fake Pey keeps its state between restarts, if set.
"""

import logging
import os
import sys
import threading
import time
from collections.abc import Callable

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from cobro_inmediato.credentials import KEY_ID_VARIABLE
from cobro_inmediato.deployment import load_deployment
from local_adapter.fake_pey import install_payment_simulator
from local_adapter.kms import ensure_key
from local_adapter.queues import QueueRunner, ensure_queues, run_schedule
from local_adapter.server import LocalApi, make_server
from local_adapter.table import ensure_table

logger = logging.getLogger("local_adapter")

_START_ATTEMPTS = 30


def _prepare_table(table_name: str) -> None:
    _require_local_endpoint("TABLE_NAME", "AWS_ENDPOINT_URL_DYNAMODB")
    client = boto3.client("dynamodb")
    table = load_deployment().table
    created = _once_reachable(lambda: ensure_table(client, table_name, table))
    logger.info("Table %s %s.", table_name, "created" if created else "already exists")


def _prepare_key(alias: str) -> None:
    _require_local_endpoint(KEY_ID_VARIABLE, "AWS_ENDPOINT_URL_KMS")
    client = boto3.client("kms")
    created = _once_reachable(lambda: ensure_key(client, alias))
    logger.info("Key %s %s.", alias, "created" if created else "already exists")


def _start_workers(prefix: str, api: LocalApi, stop: threading.Event) -> None:
    """Create the queues, then poll them and keep the schedules, each on its own thread."""
    _require_local_endpoint("QUEUE_PREFIX", "AWS_ENDPOINT_URL_SQS")
    deployment = load_deployment()
    client = boto3.client("sqs")
    urls = _once_reachable(lambda: ensure_queues(client, deployment, prefix))
    for name, url in urls.items():
        # Where the functions of this process find the queue.
        os.environ[f"QUEUE_URL_{name.upper()}"] = url
    runner = QueueRunner(
        deployment,
        client,
        urls,
        api.handler_for,
        recover=lambda: ensure_queues(client, deployment, prefix),
    )
    for name in urls:
        threading.Thread(
            target=runner.run_forever, args=(name, stop), name=f"queue-{name}", daemon=True
        ).start()
    for function, minutes in deployment.schedules.items():
        threading.Thread(
            target=run_schedule,
            args=(function, minutes, api.handler_for(function), stop),
            name=f"schedule-{function}",
            daemon=True,
        ).start()
    logger.info(
        "Queues %s polled; %s on schedule.", ", ".join(urls), ", ".join(deployment.schedules)
    )


def _require_local_endpoint(setting: str, endpoint_variable: str) -> None:
    # Never fall through to real AWS with whatever credentials the shell happens to hold.
    if not os.environ.get(endpoint_variable):
        logger.error("%s is set but %s is not; refusing to start.", setting, endpoint_variable)
        sys.exit(2)


def _once_reachable[T](action: Callable[[], T]) -> T:
    """Run a start-up action, waiting for its local service to accept connections."""
    for _ in range(_START_ATTEMPTS - 1):
        try:
            return action()
        except (BotoCoreError, ClientError):
            # ClientError too: ElasticMQ answers before it is ready to create a queue.
            time.sleep(1)
    return action()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("botocore").setLevel(logging.WARNING)
    # httpx logs one line per request, also for the ones the fake Pey answers in-process:
    # they would read as calls to api.pey.mx that never left the container.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    table_name = os.environ.get("TABLE_NAME")
    if table_name:
        _prepare_table(table_name)
    key_alias = os.environ.get(KEY_ID_VARIABLE)
    if key_alias:
        _prepare_key(key_alias)

    host = os.environ.get("LOCAL_API_HOST", "0.0.0.0")  # noqa: S104 -- runs inside a container
    port = int(os.environ.get("LOCAL_API_PORT", "8787"))
    api = LocalApi(load_deployment())
    if install_payment_simulator(api):
        logger.info("Pey is the fake one: payments are simulated at /_fake-pey.")
    else:
        logger.warning("Pey is the real one: charges created here take real money.")
    stop = threading.Event()
    queue_prefix = os.environ.get("QUEUE_PREFIX")
    if queue_prefix:
        _start_workers(queue_prefix, api, stop)
    server = make_server(host, port, api)
    logger.info("Local API listening on http://%s:%d", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Stopping.")
    finally:
        stop.set()
        server.server_close()


if __name__ == "__main__":
    main()
