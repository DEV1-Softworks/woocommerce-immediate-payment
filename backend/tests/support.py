"""What the tests of the backend share: a backend on mocked AWS and ways to call it."""

import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from standardwebhooks import Webhook

from cobro_inmediato.credentials import CredentialVault
from cobro_inmediato.secret import Secret
from cobro_inmediato.store_auth import sign_request
from cobro_inmediato.stores import StoreDirectory
from local_adapter.events import HttpRequest
from local_adapter.queues import DEAD_SUFFIX, QueueRunner
from local_adapter.server import HttpResponse, LocalApi, local_context

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_kms import KMSClient
    from mypy_boto3_sqs import SQSClient

TABLE_NAME = "cobro-inmediato-test"
HOST = "api.cobro-inmediato.test"

# Made up. The tests look for these values in logs, errors and the table.
PEY_API_KEY = "pey-live-key-THAT-MUST-STAY-SECRET-0123456789"  # gitleaks:allow
PEY_WEBHOOK_SECRET = "whsec_UGV5IHdlYmhvb2sgc2VjcmV0IGZvciB0ZXN0cw=="  # gitleaks:allow
SITE_URL = "https://tienda.example"
# What a payer's account looks like in Pey's webhooks. It must never be logged or stored.
PAYER_CLABE = "646180157000000004"
ORDER_KEY_HASH = "c0ffee" + "9a" * 29


@dataclass
class Clock:
    """The time the handlers believe it is."""

    now: datetime

    def __call__(self) -> datetime:
        return self.now

    def advance(self, by: timedelta) -> None:
        self.now += by


def logged(caplog: pytest.LogCaptureFixture) -> str:
    """Everything that reached the logs, including the fields of structured records."""
    return caplog.text + "".join(repr(vars(record)) for record in caplog.records)


def payment_event(payment: Any, **overrides: Any) -> dict[str, Any]:
    """The webhook Pey sends for a payment the fake took, as its docs describe it."""
    event: dict[str, Any] = {
        "type": "codi.qr.payment_received",
        "amount": float(payment.amount),
        "apiKeyId": payment.api_key_id,
        "codiQrId": payment.payable_id,
        "concept": payment.concept,
        "datePaid": int(payment.date_paid.timestamp()),
        "numRef": payment.reference,
        "transactionId": payment.transaction_id,
        "metadata": {
            "clabe": PAYER_CLABE,
            "bankCode": 40012,
            "accountType": 40,
            "trackingKey": "0123456789",
            "externalMetadata": dict(payment.metadata),
        },
    }
    if payment.payable_type == "API_CODI_PN":
        event["type"] = "codi.pn.payment_received"
        del event["codiQrId"]
    elif payment.payable_type == "PAYMENT_LINK":
        event = {
            "type": "payment_link.status_updated",
            "apiKeyId": payment.api_key_id,
            "paymentLinkId": payment.payable_id,
            "status": "PAID",
            "remainingAmount": 0,
            "transactions": [
                {
                    "transactionId": payment.transaction_id,
                    "paymentMethod": "CODI",
                    "datePaid": int(payment.date_paid.timestamp()),
                    "amount": float(payment.amount),
                    "metadata": {"clabe": PAYER_CLABE},
                }
            ],
        }
    return {**event, **overrides}


@dataclass(frozen=True, slots=True)
class ConnectedStore:
    store_id: str
    store_secret: Secret
    notify_secret: Secret


@dataclass(frozen=True, slots=True)
class Answer:
    """An HTTP response, decoded."""

    status: int
    headers: dict[str, str]
    body: bytes

    @property
    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def error_code(self) -> str:
        return str(self.json["error"]["code"])


@dataclass(frozen=True, slots=True)
class Backend:
    dynamodb: "DynamoDBClient"
    kms: "KMSClient"
    directory: StoreDirectory
    vault: CredentialVault
    api: LocalApi
    sqs: "SQSClient"
    queue_urls: dict[str, str]
    runner: QueueRunner

    def request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        signed_by: ConnectedStore | None = None,
        query: str = "",
    ) -> Answer:
        """Send a request through the local API: authorizer first, then the function."""
        raw = json.dumps(body).encode() if isinstance(body, dict) else (body or b"")
        all_headers = {"Host": HOST, "Content-Type": "application/json"}
        if signed_by is not None:
            all_headers.update(
                sign_request(
                    signed_by.store_secret,
                    store_id=signed_by.store_id,
                    method=method,
                    path=path,
                    query=query,
                    body=raw,
                )
            )
        all_headers.update(headers or {})
        return _answer(
            self.api.handle(
                HttpRequest(
                    method=method,
                    path=path,
                    query_string=query,
                    headers=tuple(all_headers.items()),
                    body=raw,
                    source_ip="203.0.113.7",
                )
            )
        )

    def connect(self, code: Secret, **overrides: Any) -> Answer:
        body = {
            "onboarding_code": code.reveal(),
            "pey_api_key": PEY_API_KEY,
            "pey_webhook_secret": PEY_WEBHOOK_SECRET,
            "site_url": SITE_URL,
            **overrides,
        }
        return self.request(
            "POST", "/v1/stores/connect", body={k: v for k, v in body.items() if v is not None}
        )

    def connected_store(self) -> ConnectedStore:
        """Issue a code and connect a new store with it."""
        answer = self.connect(self.directory.issue_onboarding_code().code)
        assert answer.status == 201, answer.body
        return ConnectedStore(
            store_id=answer.json["store_id"],
            store_secret=Secret(answer.json["store_secret"]),
            notify_secret=Secret(answer.json["notify_secret"]),
        )

    def charge(self, store: ConnectedStore, method: str = "qr", **overrides: Any) -> dict[str, Any]:
        """Ask for the charge of an order as the store would, and return it."""
        body: dict[str, Any] = {
            "order_id": "1001",
            "order_key_hash": ORDER_KEY_HASH,
            "amount": "150.00",
            "concept": "Pedido 1001",
            "method": method,
        }
        if method == "push":
            body["phone"] = "5512345678"
        if method == "link":
            body["success_url"] = f"{SITE_URL}/checkout/order-received/1001/"
            body["back_url"] = f"{SITE_URL}/checkout/"
        answer = self.request("POST", "/v1/charges", body={**body, **overrides}, signed_by=store)
        assert answer.status in (200, 201), answer.body
        charge: dict[str, Any] = answer.json
        return charge

    def switch(self, store: ConnectedStore, charge_id: str, method: str) -> dict[str, Any]:
        body: dict[str, Any] = {"method": method}
        if method == "push":
            body["phone"] = "5512345678"
        if method == "link":
            body["success_url"] = f"{SITE_URL}/checkout/order-received/1001/"
            body["back_url"] = f"{SITE_URL}/checkout/"
        answer = self.request(
            "POST", f"/v1/charges/{charge_id}/switch-method", body=body, signed_by=store
        )
        assert answer.status == 200, answer.body
        charge: dict[str, Any] = answer.json
        return charge

    def show(self, store: ConnectedStore, charge_id: str) -> dict[str, Any]:
        answer = self.request("GET", f"/v1/charges/{charge_id}", signed_by=store)
        assert answer.status == 200, answer.body
        charge: dict[str, Any] = answer.json
        return charge

    def pey_webhook(
        self,
        store_id: str,
        payload: dict[str, Any] | bytes,
        *,
        webhook_id: str | None = None,
        secret: str = PEY_WEBHOOK_SECRET,
        timestamp: datetime | None = None,
        headers: dict[str, str] | None = None,
    ) -> Answer:
        """Deliver a webhook as Pey would: signed over the raw body with the store's secret."""
        raw = json.dumps(payload).encode() if isinstance(payload, dict) else payload
        webhook_id = webhook_id or f"msg_{secrets.token_hex(12)}"
        timestamp = timestamp or datetime.now(UTC)
        return self.request(
            "POST",
            f"/v1/pey/webhooks/{store_id}",
            body=raw,
            headers={
                "webhook-id": webhook_id,
                "webhook-timestamp": str(int(timestamp.timestamp())),
                "webhook-signature": Webhook(secret).sign(webhook_id, timestamp, raw),
                **(headers or {}),
            },
        )

    def work(self, queue: str) -> int:
        """Run the consumer of a queue on what is waiting there. Returns the messages taken."""
        taken = 0
        while batch := self.runner.run_once(queue):
            taken += batch
        return taken

    def waiting(self, queue: str, *, dead: bool = False) -> list[dict[str, Any]]:
        """The messages that can be received from a queue right now, decoded and left there.

        Looking counts as a receive, as far as the queue is concerned.
        """
        url = self.queue_urls[queue]
        if dead:
            name = url.rsplit("/", 1)[-1] + DEAD_SUFFIX
            url = self.sqs.get_queue_url(QueueName=name)["QueueUrl"]
        seen: dict[str, dict[str, Any]] = {}
        while True:
            batch = self.sqs.receive_message(
                QueueUrl=url, MaxNumberOfMessages=10, VisibilityTimeout=0
            ).get("Messages", [])
            fresh = [message for message in batch if message["MessageId"] not in seen]
            if not fresh:
                return list(seen.values())
            for message in fresh:
                seen[message["MessageId"]] = json.loads(message["Body"])

    def run(self, function: str, event: dict[str, Any] | None = None) -> Any:
        """Invoke a function that no route leads to, with all the time it could want."""
        return self.api.handler_for(function)(
            event or {}, local_context(function, timeout_seconds=300)
        )

    def items(self, partition: str) -> list[dict[str, Any]]:
        found = self.dynamodb.query(
            TableName=TABLE_NAME,
            KeyConditionExpression="pk = :pk",
            ExpressionAttributeValues={":pk": {"S": partition}},
        )
        return [dict(item) for item in found["Items"]]

    def everything_stored(self) -> str:
        return repr(self.dynamodb.scan(TableName=TABLE_NAME)["Items"])


def _answer(response: HttpResponse) -> Answer:
    return Answer(
        status=response.status,
        headers={name.lower(): value for name, value in response.headers},
        body=response.body,
    )
