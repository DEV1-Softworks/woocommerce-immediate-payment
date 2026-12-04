"""The queues between the functions. A message never carries a secret or a payer's data.

- ``confirmations``: work for the confirmer. "Pey says this transaction (or this payment
  link) was paid: check it." Written by the function that receives Pey's webhooks.
- ``notifications``: what the notifier has to tell a store about one of its charges.

Each queue's URL is in the environment as ``QUEUE_URL_<NAME>``, set by whatever deploys
the function. Both are standard queues: a message can arrive twice or out of order, and
every consumer is written for that.

``consume`` is how a function works through a batch. A message that could not be dealt
with stays on the queue and comes back later, each time after a longer wait, until the
queue gives up and moves it to its dead-letter queue, where an alarm watches.
"""

import json
import os
import re
from collections.abc import Callable
from datetime import timedelta
from functools import cache
from typing import TYPE_CHECKING, Any

import boto3
from aws_lambda_powertools import Logger
from aws_lambda_powertools.utilities.typing import LambdaContext
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from cobro_inmediato.api import describe

if TYPE_CHECKING:
    from mypy_boto3_sqs import SQSClient

logger = Logger(child=True)

CONFIRMATIONS = "confirmations"
NOTIFICATIONS = "notifications"

# A message on ``confirmations`` is ``{"kind", "store_id", "id"}``: what to ask Pey about.
KIND_TRANSACTION = "transaction"
KIND_LINK = "link"
# What an id of Pey's may look like, to go into a URL and a log. Its ids are ULIDs.
PEY_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")

# The wait before a failed message is tried again: 30 s, 1 min, 2 min... up to 15 min.
FIRST_RETRY = timedelta(seconds=30)
LONGEST_RETRY = timedelta(minutes=15)


class TryLaterError(Exception):
    """The message cannot be dealt with now, for a reason that may pass. Its text is logged."""


def queue_url(name: str) -> str:
    return os.environ[f"QUEUE_URL_{name.upper()}"]


@cache
def sqs() -> "SQSClient":
    """The process-wide SQS client, reused between invocations."""
    return boto3.client(
        "sqs",
        config=Config(
            connect_timeout=2, read_timeout=5, retries={"mode": "standard", "max_attempts": 3}
        ),
    )


def send(name: str, message: dict[str, Any]) -> None:
    """Put a message on a queue. Raises if SQS did not take it."""
    sqs().send_message(
        QueueUrl=queue_url(name), MessageBody=json.dumps(message, separators=(",", ":"))
    )


def retry_delay(receives: int) -> timedelta:
    """How long a message waits after it failed for the ``receives``-th time."""
    doublings = min(max(receives, 1) - 1, 16)
    return min(FIRST_RETRY * (1 << doublings), LONGEST_RETRY)


def consume(
    event: dict[str, Any],
    context: LambdaContext,
    work: Callable[[dict[str, Any]], None],
    *,
    queue: str,
    reserve: timedelta,
) -> dict[str, Any]:
    """Hand each message of an SQS batch to ``work`` and report the ones that failed.

    The answer is the partial batch response Lambda expects: SQS deletes the messages that
    are not listed and delivers the listed ones again. ``work`` raises ``TryLaterError`` for
    what may pass; anything else it raises is a defect, logged without its message (it could
    quote the queue's content) and tried again all the same, so that it ends in the
    dead-letter queue. ``reserve`` is the time one message may need: with less than that
    left, the rest of the batch is put straight back.
    """
    failed: list[str] = []
    for record in event.get("Records") or []:
        message_id, handle = str(record["messageId"]), str(record["receiptHandle"])
        if context.get_remaining_time_in_millis() < reserve.total_seconds() * 1000:
            failed.append(message_id)
            _come_back(queue, handle, timedelta(0))
            continue
        problem: str | None = None
        try:
            work(_decoded(record))
        except TryLaterError as error:
            problem = str(error)
        except Exception as error:
            problem = "defect: " + describe(error)
        if problem is None:
            continue
        receives = _receives(record)
        log = logger.error if problem.startswith("defect") else logger.warning
        log("message left on the queue", queue=queue, problem=problem, receives=receives)
        failed.append(message_id)
        _come_back(queue, handle, retry_delay(receives))
    return {"batchItemFailures": [{"itemIdentifier": message_id} for message_id in failed]}


def _decoded(record: dict[str, Any]) -> dict[str, Any]:
    message = json.loads(record["body"])
    if not isinstance(message, dict):
        raise TypeError("a message must be a JSON object")
    return message


def _receives(record: dict[str, Any]) -> int:
    count = str((record.get("attributes") or {}).get("ApproximateReceiveCount", "1"))
    return int(count) if count.isdecimal() else 1


def _come_back(queue: str, handle: str, delay: timedelta) -> None:
    """Make a message visible again after ``delay``, not after the queue's own timeout."""
    try:
        sqs().change_message_visibility(
            QueueUrl=queue_url(queue),
            ReceiptHandle=handle,
            VisibilityTimeout=int(delay.total_seconds()),
        )
    except (BotoCoreError, ClientError):
        # Not worth failing for: the message comes back when the queue's timeout runs out.
        logger.warning("could not set the retry delay of a message", queue=queue)
