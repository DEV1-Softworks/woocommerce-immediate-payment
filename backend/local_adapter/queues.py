"""The local stand-in for SQS event source mappings and EventBridge schedules.

In AWS, Lambda polls each queue and invokes its consumer with a batch, and a schedule
invokes the sweeper every minute. Here ``QueueRunner`` does the polling against a local
SQS (ElasticMQ in the Docker stack, moto in the tests), builds the same event, and deletes
what the function did not report as failed. ``run_schedule`` is the clock.
"""

import json
import logging
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from botocore.exceptions import BotoCoreError, ClientError

from cobro_inmediato.deployment import Deployment
from local_adapter.server import LambdaHandler, local_context

if TYPE_CHECKING:
    from mypy_boto3_sqs import SQSClient

logger = logging.getLogger("local_adapter")

DEAD_SUFFIX = "-dead"
# How long a received message stays hidden when its function crashes. In AWS this is six
# times the function's timeout; locally nobody wants to wait that long.
VISIBILITY_TIMEOUT_SECONDS = 60
# Consumers and scheduled functions get more time than the ones behind the HTTP API.
WORKER_TIMEOUT_SECONDS = 90
_LONG_POLL_SECONDS = 5
_PAUSE_AFTER_ERROR_SECONDS = 5


def ensure_queues(client: "SQSClient", deployment: Deployment, prefix: str) -> dict[str, str]:
    """Create each queue with its dead-letter queue. Returns queue name -> queue URL."""
    urls: dict[str, str] = {}
    for name, queue in deployment.queues.items():
        dead_url = client.create_queue(QueueName=f"{prefix}-{name}{DEAD_SUFFIX}")["QueueUrl"]
        dead_arn = client.get_queue_attributes(QueueUrl=dead_url, AttributeNames=["QueueArn"])[
            "Attributes"
        ]["QueueArn"]
        urls[name] = client.create_queue(
            QueueName=f"{prefix}-{name}",
            Attributes={
                "VisibilityTimeout": str(VISIBILITY_TIMEOUT_SECONDS),
                "RedrivePolicy": json.dumps(
                    {"deadLetterTargetArn": dead_arn, "maxReceiveCount": queue.max_receives}
                ),
            },
        )["QueueUrl"]
    return urls


def sqs_event(messages: list[dict[str, Any]], queue_name: str) -> dict[str, Any]:
    """The event Lambda builds from a batch of received messages."""
    return {
        "Records": [
            {
                "messageId": message["MessageId"],
                "receiptHandle": message["ReceiptHandle"],
                "body": message["Body"],
                "attributes": dict(message.get("Attributes") or {}),
                "messageAttributes": {},
                "md5OfBody": message.get("MD5OfBody", ""),
                "eventSource": "aws:sqs",
                "eventSourceARN": f"arn:aws:sqs:local:000000000000:{queue_name}",
                "awsRegion": "local",
            }
            for message in messages
        ]
    }


class QueueRunner:
    """Feeds the messages of the deployment's queues to their consumers."""

    def __init__(
        self,
        deployment: Deployment,
        client: "SQSClient",
        urls: dict[str, str],
        handler_for: Callable[[str], LambdaHandler],
        *,
        recover: Callable[[], object] | None = None,
    ) -> None:
        self._deployment = deployment
        self._client = client
        self._urls = urls
        self._handler_for = handler_for
        # What to do when polling fails: the local SQS forgets its queues when it restarts.
        self._recover = recover

    def run_once(self, name: str, *, wait_seconds: int = 0) -> int:
        """Receive one batch from a queue and run its consumer. Returns the batch's size."""
        queue = self._deployment.queues[name]
        messages: list[Any] = self._client.receive_message(
            QueueUrl=self._urls[name],
            MaxNumberOfMessages=queue.batch_size,
            WaitTimeSeconds=wait_seconds,
            AttributeNames=["ApproximateReceiveCount"],
        ).get("Messages", [])
        if not messages:
            return 0
        try:
            result = self._handler_for(queue.consumer)(
                sqs_event(messages, name),
                local_context(queue.consumer, timeout_seconds=WORKER_TIMEOUT_SECONDS),
            )
        except Exception:
            # As in AWS: the whole batch stays on the queue and comes back later.
            logger.exception("Function %s raised", queue.consumer)
            return len(messages)
        failures = (result or {}).get("batchItemFailures") or []
        failed = {failure.get("itemIdentifier") for failure in failures}
        for message in messages:
            if message["MessageId"] not in failed:
                self._client.delete_message(
                    QueueUrl=self._urls[name], ReceiptHandle=message["ReceiptHandle"]
                )
        return len(messages)

    def run_forever(self, name: str, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.run_once(name, wait_seconds=_LONG_POLL_SECONDS)
            except (BotoCoreError, ClientError):
                logger.exception("Could not poll queue %s", name)
                stop.wait(_PAUSE_AFTER_ERROR_SECONDS)
                self._try_to_recover()

    def _try_to_recover(self) -> None:
        if self._recover is None:
            return
        try:
            self._recover()
        except (BotoCoreError, ClientError):
            logger.warning("The local SQS is still not usable.")


def run_schedule(
    function: str, minutes: int, handler: LambdaHandler, stop: threading.Event
) -> None:
    """Invoke a scheduled function every ``minutes``, starting one interval from now."""
    while not stop.wait(minutes * 60):
        try:
            handler({}, local_context(function, timeout_seconds=WORKER_TIMEOUT_SECONDS))
        except Exception:
            logger.exception("Function %s raised", function)
