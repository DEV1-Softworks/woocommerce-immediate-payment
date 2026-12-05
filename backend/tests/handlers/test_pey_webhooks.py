"""Receiving Pey's webhooks: verify, then parse, then queue the question. Never believe."""

import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError
from standardwebhooks import Webhook

from cobro_inmediato import queues
from cobro_inmediato.credentials import CredentialKind
from cobro_inmediato.handlers import pey_webhooks as handler
from cobro_inmediato.secret import Secret
from local_adapter.events import HttpRequest
from pey_client import FakePeyApi
from tests.support import (
    HOST,
    PAYER_CLABE,
    PEY_API_KEY,
    PEY_WEBHOOK_SECRET,
    Backend,
    Clock,
    ConnectedStore,
    logged,
    payment_event,
)

OTHER_SECRET = "whsec_" + base64.b64encode(b"the secret of some other store!!").decode()
TRANSACTION = "01JE5ZK3T8Q4V9M2N7P6R5S4T3"


def event(**overrides: Any) -> dict[str, Any]:
    """A QR payment as Pey announces it."""
    return {
        "type": "codi.qr.payment_received",
        "amount": 150.0,
        "apiKeyId": "01JAPIKEY",
        "codiQrId": "ABCD2345",
        "concept": "Pedido 1001",
        "datePaid": 1796385600,
        "numRef": "1001",
        "transactionId": TRANSACTION,
        "metadata": {
            "clabe": PAYER_CLABE,
            "bankCode": 40012,
            "externalMetadata": {"charge_id": "ch_" + "a" * 32},
        },
        **overrides,
    }


def webhook_items(backend: Backend) -> list[dict[str, Any]]:
    scan = backend.dynamodb.scan(TableName="cobro-inmediato-test")["Items"]
    return [dict(item) for item in scan if item["pk"]["S"].startswith("WEBHOOK#")]


# --- Accepted ---------------------------------------------------------------------------


def test_a_signed_payment_event_is_recorded_and_queued_for_confirmation(
    backend: Backend, store: ConnectedStore, clock: Clock
) -> None:
    answer = backend.pey_webhook(store.store_id, event(), webhook_id="msg_2a")

    assert answer.status == 200
    assert answer.json == {"received": True}
    assert answer.headers["cache-control"] == "no-store"
    assert backend.waiting(queues.CONFIRMATIONS) == [
        {"kind": "transaction", "store_id": store.store_id, "id": TRANSACTION}
    ]
    [item] = webhook_items(backend)
    assert item["pk"]["S"].startswith(f"WEBHOOK#{store.store_id}#")
    assert "msg_2a" not in item["pk"]["S"]
    assert set(item) == {"pk", "sk", "event_type", "received_at", "queued_at", "ttl"}
    assert item["event_type"]["S"] == "codi.qr.payment_received"
    assert int(item["ttl"]["N"]) == int((clock.now + timedelta(hours=72)).timestamp())


@pytest.mark.parametrize(
    ("payload", "work"),
    [
        (
            event(type="codi.pn.payment_received"),
            {"kind": "transaction", "id": TRANSACTION},
        ),
        (
            {
                "type": "payment_link.status_updated",
                "paymentLinkId": "01JLINK",
                "status": "PAID",
                "transactions": [{"transactionId": TRANSACTION}],
            },
            {"kind": "link", "id": "01JLINK"},
        ),
        (
            # Nothing was paid yet, as far as the event says. Pey is asked all the same.
            {
                "type": "payment_link.status_updated",
                "paymentLinkId": "01JLINK",
                "status": "pending",
            },
            {"kind": "link", "id": "01JLINK"},
        ),
    ],
)
def test_each_kind_of_payment_event_queues_what_to_ask_pey(
    backend: Backend, store: ConnectedStore, payload: dict[str, Any], work: dict[str, str]
) -> None:
    assert backend.pey_webhook(store.store_id, payload).status == 200

    assert backend.waiting(queues.CONFIRMATIONS) == [{**work, "store_id": store.store_id}]


def test_only_the_id_to_ask_about_leaves_the_payload(
    backend: Backend, store: ConnectedStore, caplog: pytest.LogCaptureFixture
) -> None:
    payload = event(amount=1_000_000.0, concept="SECRET-CONCEPT")

    backend.pey_webhook(store.store_id, payload)

    everything = (
        logged(caplog) + backend.everything_stored() + repr(backend.waiting(queues.CONFIRMATIONS))
    )
    assert "pey webhook accepted" in everything
    assert PAYER_CLABE not in everything
    assert "SECRET-CONCEPT" not in everything
    assert "1000000" not in everything
    assert PEY_WEBHOOK_SECRET not in everything
    assert PEY_WEBHOOK_SECRET.removeprefix("whsec_") not in everything
    assert PEY_API_KEY not in everything


def test_a_base64_encoded_body_is_verified_as_the_bytes_pey_signed(
    backend: Backend, store: ConnectedStore
) -> None:
    raw = json.dumps(event()).encode()
    now = datetime.now(UTC)
    lambda_event = {
        "version": "2.0",
        "routeKey": "POST /v1/pey/webhooks/{store_id}",
        "rawPath": f"/v1/pey/webhooks/{store.store_id}",
        "rawQueryString": "",
        "headers": {
            "webhook-id": "msg_b64",
            "webhook-timestamp": str(int(now.timestamp())),
            "webhook-signature": Webhook(PEY_WEBHOOK_SECRET).sign("msg_b64", now, raw),
        },
        "pathParameters": {"store_id": store.store_id},
        "requestContext": {
            "http": {"method": "POST", "path": f"/v1/pey/webhooks/{store.store_id}"},
            "requestId": "request-1",
            "stage": "$default",
        },
        "body": base64.b64encode(raw).decode(),
        "isBase64Encoded": True,
    }

    answer = backend.run("pey_webhooks", lambda_event)

    assert answer["statusCode"] == 200
    assert len(backend.waiting(queues.CONFIRMATIONS)) == 1


# --- Delivered again --------------------------------------------------------------------


def test_the_same_delivery_twice_is_queued_once(
    backend: Backend, store: ConnectedStore, caplog: pytest.LogCaptureFixture
) -> None:
    first = backend.pey_webhook(store.store_id, event(), webhook_id="msg_same")
    second = backend.pey_webhook(store.store_id, event(), webhook_id="msg_same")

    assert (first.status, second.status) == (200, 200)
    assert second.json == {"received": True}
    assert len(backend.waiting(queues.CONFIRMATIONS)) == 1
    assert len(webhook_items(backend)) == 1
    assert "pey webhook repeated" in caplog.text


def test_the_same_id_is_a_different_delivery_for_another_store(backend: Backend) -> None:
    one, other = backend.connected_store(), backend.connected_store()

    backend.pey_webhook(one.store_id, event(), webhook_id="msg_same")
    backend.pey_webhook(other.store_id, event(), webhook_id="msg_same")

    assert len(backend.waiting(queues.CONFIRMATIONS)) == 2
    assert len(webhook_items(backend)) == 2


def test_a_delivery_whose_work_never_reached_the_queue_is_queued_when_pey_sends_it_again(
    backend: Backend, store: ConnectedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    send = queues.send

    def fail(name: str, message: dict[str, Any]) -> None:
        raise ClientError({"Error": {"Code": "ServiceUnavailable"}}, "SendMessage")

    monkeypatch.setattr(queues, "send", fail)
    failed = backend.pey_webhook(store.store_id, event(), webhook_id="msg_retry")

    # Pey is told it did not work, and the delivery is on record without its work.
    assert failed.status == 500
    assert backend.waiting(queues.CONFIRMATIONS) == []
    [item] = webhook_items(backend)
    assert "queued_at" not in item

    monkeypatch.setattr(queues, "send", send)
    again = backend.pey_webhook(store.store_id, event(), webhook_id="msg_retry")

    assert again.status == 200
    assert len(backend.waiting(queues.CONFIRMATIONS)) == 1
    [item] = webhook_items(backend)
    assert "queued_at" in item
    # And from then on it is a repetition.
    backend.pey_webhook(store.store_id, event(), webhook_id="msg_retry")
    assert len(backend.waiting(queues.CONFIRMATIONS)) == 1


# --- Acknowledged and ignored ------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "bank.account.updated", "bankAccountId": "01JBANK", "clabe": PAYER_CLABE},
        {"type": "something.new", "transactionId": TRANSACTION},
        {"transactionId": TRANSACTION},
        event(transactionId=None),
        event(transactionId=""),
        event(transactionId="../../payment-link/01J"),
        event(transactionId="a" * 129),
        event(transactionId=12345),
        event(type=["codi.qr.payment_received"]),
        {"type": "payment_link.status_updated", "status": "PAID"},
        {"data": event()},
        b"[1, 2, 3]",
        b'"codi.qr.payment_received"',
        b"not json at all",
        b"",
        b"\xff\xfe\x00",
    ],
)
def test_a_signed_event_there_is_nothing_to_do_about_is_acknowledged_and_dropped(
    backend: Backend,
    store: ConnectedStore,
    payload: dict[str, Any] | bytes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Bytes that are not text reach the function base64-encoded, as API Gateway sends them.
    binary = isinstance(payload, bytes) and not payload.isascii()
    answer = backend.pey_webhook(
        store.store_id,
        payload,
        headers={"Content-Type": "application/octet-stream"} if binary else None,
    )

    assert answer.status == 200
    assert answer.json == {"received": True}
    assert backend.waiting(queues.CONFIRMATIONS) == []
    assert webhook_items(backend) == []
    text = logged(caplog)
    assert "pey webhook acknowledged" in text
    assert PAYER_CLABE not in text
    assert "something.new" not in text


# --- Refused ----------------------------------------------------------------------------


def refused(backend: Backend, answer: Any, status: int, code: str) -> None:
    assert answer.status == status, answer.body
    assert answer.error_code == code
    assert backend.waiting(queues.CONFIRMATIONS) == []
    assert webhook_items(backend) == []


def test_a_signature_made_with_another_secret_is_refused(
    backend: Backend, store: ConnectedStore, caplog: pytest.LogCaptureFixture
) -> None:
    answer = backend.pey_webhook(store.store_id, event(), secret=OTHER_SECRET)

    refused(backend, answer, 401, "invalid_signature")
    text = logged(caplog)
    assert "signature does not verify" in text
    assert PAYER_CLABE not in text
    assert TRANSACTION not in text


def test_the_secret_of_one_store_does_not_sign_for_another(
    backend: Backend, store: ConnectedStore
) -> None:
    other = backend.connected_store()
    backend.vault.put(other.store_id, CredentialKind.PEY_WEBHOOK_SECRET, Secret(OTHER_SECRET))

    # Signed with the first store's secret, sent to the second store's address.
    answer = backend.pey_webhook(other.store_id, event())

    refused(backend, answer, 401, "invalid_signature")
    assert backend.pey_webhook(other.store_id, event(), secret=OTHER_SECRET).status == 200


def test_a_body_changed_after_signing_is_refused(backend: Backend, store: ConnectedStore) -> None:
    now = datetime.now(UTC)
    signed = json.dumps(event()).encode()
    sent = json.dumps(event(transactionId="01JANOTHERTRANSACTION00000")).encode()

    answer = backend.pey_webhook(
        store.store_id,
        sent,
        webhook_id="msg_tampered",
        timestamp=now,
        headers={
            "webhook-signature": Webhook(PEY_WEBHOOK_SECRET).sign("msg_tampered", now, signed)
        },
    )

    refused(backend, answer, 401, "invalid_signature")


def test_a_signature_is_bound_to_its_id_and_its_timestamp(
    backend: Backend, store: ConnectedStore
) -> None:
    now = datetime.now(UTC)
    raw = json.dumps(event()).encode()
    signature = Webhook(PEY_WEBHOOK_SECRET).sign("msg_original", now, raw)

    other_id = backend.pey_webhook(
        store.store_id, raw, webhook_id="msg_other", headers={"webhook-signature": signature}
    )
    other_time = backend.pey_webhook(
        store.store_id,
        raw,
        webhook_id="msg_original",
        headers={
            "webhook-signature": signature,
            "webhook-timestamp": str(int(now.timestamp()) + 1),
        },
    )

    refused(backend, other_id, 401, "invalid_signature")
    refused(backend, other_time, 401, "invalid_signature")


@pytest.mark.parametrize("offset", [timedelta(minutes=-6), timedelta(minutes=6)])
def test_a_delivery_signed_too_long_ago_or_in_the_future_is_refused_before_any_secret_is_read(
    backend: Backend,
    store: ConnectedStore,
    offset: timedelta,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(backend.vault, "get", None)

    answer = backend.pey_webhook(store.store_id, event(), timestamp=datetime.now(UTC) + offset)

    refused(backend, answer, 401, "invalid_signature")
    assert "timestamp outside tolerance" in logged(caplog)


@pytest.mark.parametrize(
    "headers",
    [
        {"webhook-id": ""},
        {"webhook-id": "x" * 257},
        {"webhook-id": "msg\twith\ttabs"},
        {"webhook-signature": ""},
        {"webhook-signature": "v1," + "A" * 1100},
        {"webhook-timestamp": ""},
        {"webhook-timestamp": "yesterday"},
        {"webhook-timestamp": "1e9"},
    ],
)
def test_malformed_headers_are_refused_before_any_secret_is_read(
    backend: Backend,
    store: ConnectedStore,
    headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(backend.vault, "get", None)

    answer = backend.pey_webhook(store.store_id, event(), headers=headers)

    refused(backend, answer, 401, "invalid_signature")


def test_a_request_without_the_signature_headers_is_refused(
    backend: Backend, store: ConnectedStore
) -> None:
    answer = backend.request("POST", f"/v1/pey/webhooks/{store.store_id}", body=event())

    refused(backend, answer, 401, "invalid_signature")


@pytest.mark.parametrize(
    "store_id",
    ["st_ffffffffffffffffffffffff", "st_short", "ST_0123456789ABCDEF01234567", "..%2F..%2Fstores"],
)
def test_an_address_of_no_store_is_not_found(
    backend: Backend, store: ConnectedStore, store_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(backend.vault, "get", None)

    answer = backend.pey_webhook(store_id, event())

    refused(backend, answer, 404, "store_not_found")


def test_a_store_that_is_not_active_takes_no_webhooks(
    backend: Backend, store: ConnectedStore
) -> None:
    backend.dynamodb.update_item(
        TableName="cobro-inmediato-test",
        Key={"pk": {"S": f"STORE#{store.store_id}"}, "sk": {"S": "STORE"}},
        UpdateExpression="SET #status = :suspended",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":suspended": {"S": "suspended"}},
    )

    refused(backend, backend.pey_webhook(store.store_id, event()), 404, "store_not_found")


def test_a_store_without_a_webhook_secret_refuses_everything(
    backend: Backend, store: ConnectedStore, caplog: pytest.LogCaptureFixture
) -> None:
    backend.vault.delete(store.store_id, CredentialKind.PEY_WEBHOOK_SECRET)

    refused(backend, backend.pey_webhook(store.store_id, event()), 401, "invalid_signature")
    assert "store has no pey webhook secret" in logged(caplog)


def test_a_body_too_large_is_refused_before_any_secret_is_read(
    backend: Backend, store: ConnectedStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(backend.vault, "get", None)
    payload = event(concept="x" * handler.MAX_BODY_BYTES)

    refused(backend, backend.pey_webhook(store.store_id, payload), 413, "body_too_large")


def test_the_address_takes_only_post(backend: Backend, store: ConnectedStore) -> None:
    answer = backend.request("GET", f"/v1/pey/webhooks/{store.store_id}")

    assert answer.status == 404


def test_the_store_request_signature_does_not_open_the_webhook_address(
    backend: Backend, store: ConnectedStore
) -> None:
    # A store signs its own requests with `store_secret`. That is not Pey's signature.
    answer = backend.request(
        "POST", f"/v1/pey/webhooks/{store.store_id}", body=event(), signed_by=store
    )

    refused(backend, answer, 401, "invalid_signature")


# --- With a real payment behind it -------------------------------------------------------


def test_an_event_of_a_payment_the_fake_took_is_queued_with_its_transaction(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    charge = backend.charge(store)
    [qr] = [call for call in pey.calls if call == "POST /codi/qr"]
    assert qr
    stored = backend.items(f"CHARGE#{charge['charge_id']}")[0]
    qr_id = stored["instruments"]["L"][0]["M"]["qr_id"]["S"]
    payment = pey.pay_qr(qr_id)

    assert backend.pey_webhook(store.store_id, payment_event(payment)).status == 200

    assert backend.waiting(queues.CONFIRMATIONS) == [
        {"kind": "transaction", "store_id": store.store_id, "id": payment.transaction_id}
    ]


def test_the_local_api_routes_the_webhook_address(backend: Backend, store: ConnectedStore) -> None:
    response = backend.api.handle(
        HttpRequest(
            method="POST",
            path=f"/v1/pey/webhooks/{store.store_id}",
            query_string="",
            headers=(("Host", HOST),),
            body=b"{}",
            source_ip="203.0.113.7",
        )
    )

    assert response.status == 401
