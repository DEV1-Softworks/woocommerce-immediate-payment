"""The record of the webhooks Pey delivered, so that each one is acted on once.

One ``WEBHOOK#<store>#<hash of the webhook-id>`` item per delivery, kept for 72 hours.
It holds when the delivery came and what kind of event it announced: never the payload,
which carries the payer's CLABE.

A delivery is recorded before its work is queued, and marked as queued afterwards. A
repeated delivery is dropped only when the first one is known to have reached the queue;
if the function died in between, the repetition is what puts the work there.
"""

import hashlib
import os
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import TYPE_CHECKING, Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

TABLE_NAME_VARIABLE = "TABLE_NAME"
KEPT_FOR = timedelta(hours=72)


class Deliveries:
    """Stores which webhook deliveries were seen. Every write is conditional."""

    def __init__(self, *, table_name: str, dynamodb: "DynamoDBClient") -> None:
        self._table_name = table_name
        self._dynamodb = dynamodb

    def record(self, store_id: str, webhook_id: str, *, event_type: str, now: datetime) -> bool:
        """Record a delivery. False if this ``webhook-id`` was recorded before."""
        try:
            self._dynamodb.put_item(
                TableName=self._table_name,
                Item={
                    **_key(store_id, webhook_id),
                    "event_type": {"S": event_type},
                    "received_at": {"S": _iso(now)},
                    "ttl": {"N": str(int((now + KEPT_FOR).timestamp()))},
                },
                ConditionExpression="attribute_not_exists(pk)",
            )
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            return False
        return True

    def was_queued(self, store_id: str, webhook_id: str) -> bool:
        """Whether the work of a recorded delivery is known to have reached the queue."""
        found = self._dynamodb.get_item(
            TableName=self._table_name, Key=_key(store_id, webhook_id), ConsistentRead=True
        )
        return "queued_at" in found.get("Item", {})

    def mark_queued(self, store_id: str, webhook_id: str, *, now: datetime) -> None:
        self._dynamodb.update_item(
            TableName=self._table_name,
            Key=_key(store_id, webhook_id),
            UpdateExpression="SET queued_at = :now",
            ConditionExpression="attribute_exists(pk)",
            ExpressionAttributeValues={":now": {"S": _iso(now)}},
        )


@cache
def deliveries() -> Deliveries:
    """The record of this deployment's table. The client is reused between invocations."""
    return Deliveries(
        table_name=os.environ[TABLE_NAME_VARIABLE],
        dynamodb=boto3.client(
            "dynamodb",
            config=Config(
                connect_timeout=2, read_timeout=5, retries={"mode": "standard", "max_attempts": 3}
            ),
        ),
    )


def _key(store_id: str, webhook_id: str) -> dict[str, Any]:
    # Pey chooses the id and does not document its shape: the hash keeps the key bounded.
    digest = hashlib.sha256(webhook_id.encode()).hexdigest()
    return {"pk": {"S": f"WEBHOOK#{store_id}#{digest}"}, "sk": {"S": "WEBHOOK"}}


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")
