"""Entry point: ``python -m local_adapter``. Configured through environment variables.

- ``LOCAL_API_HOST`` / ``LOCAL_API_PORT``: where to listen (default ``0.0.0.0:8787``).
- ``TABLE_NAME``: the DynamoDB table to create on start-up, if set.
- ``AWS_ENDPOINT_URL_DYNAMODB``: must point at DynamoDB Local whenever ``TABLE_NAME`` is set.
"""

import logging
import os
import sys
import time

import boto3
from botocore.exceptions import BotoCoreError

from cobro_inmediato.deployment import load_deployment
from local_adapter.server import LocalApi, make_server
from local_adapter.table import ensure_table

logger = logging.getLogger("local_adapter")

_TABLE_ATTEMPTS = 30


def _prepare_table(table_name: str) -> None:
    # Never fall through to real AWS with whatever credentials the shell happens to hold.
    if not os.environ.get("AWS_ENDPOINT_URL_DYNAMODB"):
        logger.error("TABLE_NAME is set but AWS_ENDPOINT_URL_DYNAMODB is not; refusing to start.")
        sys.exit(2)

    client = boto3.client("dynamodb")
    table = load_deployment().table
    for attempt in range(1, _TABLE_ATTEMPTS + 1):
        try:
            created = ensure_table(client, table_name, table)
        except BotoCoreError:
            if attempt == _TABLE_ATTEMPTS:
                raise
            time.sleep(1)
        else:
            logger.info("Table %s %s.", table_name, "created" if created else "already exists")
            return


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("botocore").setLevel(logging.WARNING)

    table_name = os.environ.get("TABLE_NAME")
    if table_name:
        _prepare_table(table_name)

    host = os.environ.get("LOCAL_API_HOST", "0.0.0.0")  # noqa: S104 -- runs inside a container
    port = int(os.environ.get("LOCAL_API_PORT", "8787"))
    server = make_server(host, port, LocalApi(load_deployment()))
    logger.info("Local API listening on http://%s:%d", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Stopping.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
