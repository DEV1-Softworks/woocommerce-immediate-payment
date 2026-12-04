"""The local stand-in for the queue consumers and the schedule must behave like Lambda's."""

import contextlib
import json
import threading
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from cobro_inmediato.deployment import Deployment, parse_deployment
from local_adapter.queues import QueueRunner, ensure_queues, run_schedule, sqs_event


@pytest.fixture
def deployment() -> Deployment:
    return parse_deployment(
        {
            "table": {
                "partition_key": "pk",
                "sort_key": "sk",
                "ttl_attribute": "ttl",
                "indexes": [],
            },
            "credential_purposes": ["pey_api_key"],
            "functions": {"worker": {"module": "unused"}, "clock": {"module": "unused"}},
            "routes": [],
            "queues": {"work": {"consumer": "worker", "batch_size": 2, "max_receives": 3}},
            "schedules": {"clock": {"every_minutes": 1}},
        }
    )


class Worker:
    """A consumer that fails what it is told to fail, and remembers what it saw."""

    def __init__(self) -> None:
        self.batches: list[list[dict[str, Any]]] = []
        self.fail: set[str] = set()
        self.crash = False
        self.contexts: list[Any] = []

    def __call__(self, event: dict[str, Any], context: Any) -> dict[str, Any]:
        self.contexts.append(context)
        self.batches.append(event["Records"])
        if self.crash:
            raise RuntimeError("the function crashed")
        return {
            "batchItemFailures": [
                {"itemIdentifier": record["messageId"]}
                for record in event["Records"]
                if record["body"] in self.fail
            ]
        }


def test_each_queue_gets_a_dead_letter_queue_with_the_receive_limit(deployment: Deployment) -> None:
    with mock_aws():
        client = boto3.client("sqs")

        urls = ensure_queues(client, deployment, "local")

        assert set(urls) == {"work"}
        assert urls["work"].endswith("/local-work")
        attributes = client.get_queue_attributes(
            QueueUrl=urls["work"], AttributeNames=["RedrivePolicy", "VisibilityTimeout"]
        )["Attributes"]
        policy = json.loads(attributes["RedrivePolicy"])
        assert policy["maxReceiveCount"] == 3
        assert policy["deadLetterTargetArn"].endswith(":local-work-dead")
        # Starting again finds the same queues.
        assert ensure_queues(client, deployment, "local") == urls


def test_a_batch_is_given_to_the_consumer_and_deleted(deployment: Deployment) -> None:
    with mock_aws():
        client = boto3.client("sqs")
        urls = ensure_queues(client, deployment, "local")
        worker = Worker()
        runner = QueueRunner(deployment, client, urls, lambda name: worker)
        for body in ("a", "b", "c"):
            client.send_message(QueueUrl=urls["work"], MessageBody=body)

        assert runner.run_once("work") == 2
        assert runner.run_once("work") == 1
        assert runner.run_once("work") == 0

        assert [len(batch) for batch in worker.batches] == [2, 1]
        record = worker.batches[0][0]
        assert record["eventSource"] == "aws:sqs"
        assert record["attributes"]["ApproximateReceiveCount"] == "1"
        assert record["receiptHandle"]
        assert worker.contexts[0].function_name == "worker"
        assert worker.contexts[0].get_remaining_time_in_millis() > 60_000


def test_what_the_consumer_reports_as_failed_stays_and_ends_in_the_dead_letter_queue(
    deployment: Deployment,
) -> None:
    with mock_aws():
        client = boto3.client("sqs")
        urls = ensure_queues(client, deployment, "local")
        worker = Worker()
        worker.fail = {"bad"}
        runner = QueueRunner(deployment, client, urls, lambda name: worker)
        client.send_message(QueueUrl=urls["work"], MessageBody="good")
        client.send_message(QueueUrl=urls["work"], MessageBody="bad")

        runner.run_once("work")
        for _ in range(5):
            # The failed message is still hidden: make it come back.
            for record in worker.batches[-1]:
                # Once it is in the dead-letter queue its handle is no longer valid.
                with contextlib.suppress(ClientError):
                    client.change_message_visibility(
                        QueueUrl=urls["work"],
                        ReceiptHandle=record["receiptHandle"],
                        VisibilityTimeout=0,
                    )
            runner.run_once("work")

        seen = [record["body"] for batch in worker.batches for record in batch]
        assert seen.count("good") == 1
        assert seen.count("bad") == 3
        dead_url = client.get_queue_url(QueueName="local-work-dead")["QueueUrl"]
        [dead] = client.receive_message(QueueUrl=dead_url)["Messages"]
        assert dead["Body"] == "bad"


def test_a_consumer_that_crashes_keeps_its_whole_batch(deployment: Deployment) -> None:
    with mock_aws():
        client = boto3.client("sqs")
        urls = ensure_queues(client, deployment, "local")
        worker = Worker()
        worker.crash = True
        runner = QueueRunner(deployment, client, urls, lambda name: worker)
        client.send_message(QueueUrl=urls["work"], MessageBody="a")

        assert runner.run_once("work") == 1

        attributes = client.get_queue_attributes(
            QueueUrl=urls["work"], AttributeNames=["ApproximateNumberOfMessagesNotVisible"]
        )["Attributes"]
        assert attributes["ApproximateNumberOfMessagesNotVisible"] == "1"


def test_the_event_is_shaped_like_the_one_lambda_builds() -> None:
    event = sqs_event(
        [
            {
                "MessageId": "m-1",
                "ReceiptHandle": "r-1",
                "Body": "{}",
                "Attributes": {"ApproximateReceiveCount": "2"},
            }
        ],
        "work",
    )

    [record] = event["Records"]
    assert record["messageId"] == "m-1"
    assert record["receiptHandle"] == "r-1"
    assert record["body"] == "{}"
    assert record["attributes"] == {"ApproximateReceiveCount": "2"}
    assert record["eventSourceARN"].endswith(":work")


def test_a_scheduled_function_runs_on_every_tick_and_survives_its_own_crashes() -> None:
    runs: list[str] = []

    class Ticks:
        """A stop event that lets three intervals pass and then stops."""

        def wait(self, seconds: float) -> bool:
            assert seconds == 120
            return len(runs) >= 3

    def clock(event: dict[str, Any], context: Any) -> None:
        runs.append(context.function_name)
        if len(runs) == 2:
            raise RuntimeError("one bad run")

    stop: Any = Ticks()
    run_schedule("clock", 2, clock, stop)

    assert runs == ["clock", "clock", "clock"]


def test_polling_stops_when_asked(deployment: Deployment) -> None:
    with mock_aws():
        client = boto3.client("sqs")
        urls = ensure_queues(client, deployment, "local")
        worker = Worker()
        runner = QueueRunner(deployment, client, urls, lambda name: worker)
        stop = threading.Event()
        stop.set()

        runner.run_forever("work", stop)

        assert worker.batches == []
