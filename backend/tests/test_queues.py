"""Sending to a queue and working through a batch of it."""

import json
from datetime import timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError

from cobro_inmediato import queues
from cobro_inmediato.queues import TryLaterError, consume, retry_delay
from local_adapter.queues import sqs_event
from local_adapter.server import local_context
from tests.support import Backend, logged

QUEUE = queues.NOTIFICATIONS
PLENTY = timedelta(seconds=1)


def batch(backend: Backend, *messages: Any) -> dict[str, Any]:
    """Put messages on the queue and receive them as Lambda would."""
    for message in messages:
        body = message if isinstance(message, str) else json.dumps(message)
        backend.sqs.send_message(QueueUrl=backend.queue_urls[QUEUE], MessageBody=body)
    received: list[Any] = backend.sqs.receive_message(
        QueueUrl=backend.queue_urls[QUEUE],
        MaxNumberOfMessages=10,
        AttributeNames=["ApproximateReceiveCount"],
    )["Messages"]
    return sqs_event(received, QUEUE)


def run(event: dict[str, Any], work: Any, *, seconds_left: float = 60) -> list[str]:
    context = local_context("test", timeout_seconds=seconds_left)
    result = consume(event, context, work, queue=QUEUE, reserve=PLENTY)  # type: ignore[arg-type]
    return [failure["itemIdentifier"] for failure in result["batchItemFailures"]]


@pytest.fixture
def delays(backend: Backend, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The visibility timeouts given to the messages that were left on the queue."""
    seen: list[int] = []
    client = queues.sqs()
    change = client.change_message_visibility

    def spy(**arguments: Any) -> Any:
        seen.append(arguments["VisibilityTimeout"])
        return change(**arguments)

    monkeypatch.setattr(client, "change_message_visibility", spy)
    return seen


@pytest.mark.parametrize(
    ("receives", "seconds"),
    [(0, 30), (1, 30), (2, 60), (3, 120), (4, 240), (5, 480), (6, 900), (7, 900), (10_000, 900)],
)
def test_a_failed_message_waits_longer_each_time_up_to_fifteen_minutes(
    receives: int, seconds: int
) -> None:
    assert retry_delay(receives) == timedelta(seconds=seconds)


def test_a_message_is_sent_as_compact_json(backend: Backend) -> None:
    queues.send(queues.CONFIRMATIONS, {"kind": "transaction", "store_id": "st_1", "id": "01TX"})

    [message] = backend.sqs.receive_message(QueueUrl=backend.queue_urls["confirmations"])[
        "Messages"
    ]
    assert message["Body"] == '{"kind":"transaction","store_id":"st_1","id":"01TX"}'
    assert backend.waiting(queues.NOTIFICATIONS) == []


def test_a_batch_that_goes_well_reports_no_failure(backend: Backend, delays: list[int]) -> None:
    done: list[dict[str, Any]] = []

    failed = run(batch(backend, {"n": 1}, {"n": 2}), done.append)

    assert failed == []
    assert sorted(message["n"] for message in done) == [1, 2]
    assert delays == []


def test_a_message_to_try_later_is_reported_and_delayed_and_the_others_are_done(
    backend: Backend, delays: list[int], caplog: pytest.LogCaptureFixture
) -> None:
    done: list[int] = []

    def work(message: dict[str, Any]) -> None:
        if message["n"] == 2:
            raise TryLaterError("the store answered 503")
        done.append(message["n"])

    event = batch(backend, {"n": 1}, {"n": 2}, {"n": 3})
    failed = run(event, work)

    [bad] = [record for record in event["Records"] if json.loads(record["body"])["n"] == 2]
    assert failed == [bad["messageId"]]
    assert sorted(done) == [1, 3]
    assert delays == [30]
    assert "message left on the queue" in caplog.text
    assert "the store answered 503" in logged(caplog)


def test_the_delay_grows_with_the_times_the_message_was_received(
    backend: Backend, delays: list[int]
) -> None:
    def never(message: dict[str, Any]) -> None:
        raise TryLaterError("not yet")

    event = batch(backend, {"n": 1})
    event["Records"][0]["attributes"]["ApproximateReceiveCount"] = "4"

    run(event, never)

    assert delays == [240]


def test_a_defect_is_logged_without_its_message_and_does_not_sink_the_batch(
    backend: Backend, delays: list[int], caplog: pytest.LogCaptureFixture
) -> None:
    done: list[int] = []

    def work(message: dict[str, Any]) -> None:
        if message["n"] == 1:
            raise ValueError("clabe 646180157000000004 of the payer")
        done.append(message["n"])

    event = batch(backend, {"n": 1}, {"n": 2})
    failed = run(event, work)

    assert len(failed) == 1
    assert done == [2]
    assert delays == [30]
    text = logged(caplog)
    assert "defect: ValueError at test_queues.py" in text
    assert "646180157000000004" not in text
    assert any(record.levelname == "ERROR" for record in caplog.records)


@pytest.mark.parametrize("body", ["not json", "[1, 2]", '"text"', "null"])
def test_a_message_that_is_not_a_json_object_is_a_defect(
    backend: Backend, delays: list[int], body: str
) -> None:
    done: list[dict[str, Any]] = []

    failed = run(batch(backend, body), done.append)

    assert len(failed) == 1
    assert done == []


def test_with_no_time_left_the_rest_of_the_batch_goes_straight_back(
    backend: Backend, delays: list[int]
) -> None:
    done: list[dict[str, Any]] = []

    event = batch(backend, {"n": 1}, {"n": 2})
    failed = run(event, done.append, seconds_left=0.5)

    assert sorted(failed) == sorted(record["messageId"] for record in event["Records"])
    assert done == []
    assert delays == [0, 0]
    assert len(backend.waiting(QUEUE)) == 2


def test_a_delay_that_cannot_be_set_does_not_fail_the_batch(
    backend: Backend, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(**arguments: Any) -> Any:
        raise ClientError({"Error": {"Code": "ReceiptHandleIsInvalid"}}, "ChangeMessageVisibility")

    monkeypatch.setattr(queues.sqs(), "change_message_visibility", refuse)

    def never(message: dict[str, Any]) -> None:
        raise TryLaterError("not yet")

    failed = run(batch(backend, {"n": 1}), never)

    assert len(failed) == 1
    assert "could not set the retry delay of a message" in caplog.text


def test_an_empty_event_is_nothing_to_do(backend: Backend) -> None:
    assert run({}, lambda message: None) == []
    assert run({"Records": []}, lambda message: None) == []
