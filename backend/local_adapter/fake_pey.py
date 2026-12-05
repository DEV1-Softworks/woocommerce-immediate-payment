"""Plays the payer, and then Pey, for the local backend: ``/_fake-pey``.

With ``PEY_MODE=fake`` nobody ever pays: the fake Pey waits for a test or a developer to do
it. This is where they do. One request pays the instrument a buyer is looking at and then
does what Pey does next, which is to call the backend's webhook route, signed with the
store's Pey webhook secret:

    POST /_fake-pey/payments
    {"order_id": "123", "store_id": "st_...", "amount": "1.00", "webhooks": 2}

- ``order_id``: the store's order. Required.
- ``store_id``: whose order, when two connected stores have an order with that number.
- ``amount``: pay this instead of the amount of the charge (a QR only), to see a payment
  that does not match.
- ``webhooks``: how many times Pey's webhook is delivered, with one ``webhook-id``.
  1 by default; 2 or more to see that a repeated webhook changes nothing; 0 for a webhook
  that never arrives, so the payment is found when the charge's time runs out.

Everything after the payment is the real thing: the webhook goes through the same route,
is verified with the same secret and is confirmed against the (fake) Pey by the same
confirmer as in AWS. Nothing here marks a charge paid.

The request must say ``Content-Type: application/json``, which no web page open in the
developer's browser can send to this port without asking first.

``GET /_fake-pey`` says that the fake is the one answering. The paths exist only in the
local adapter and only in fake mode: none of this is in the Lambda package. Whoever can
reach the adapter's port can use them, which is why Compose publishes it on loopback only.
"""

import json
import logging
import os
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from http import HTTPStatus
from typing import Any

import boto3
from standardwebhooks import Webhook

from cobro_inmediato.charges import (
    METHOD_LINK,
    METHOD_PUSH,
    METHOD_QR,
    STATE_ACTIVE,
    Charge,
    Instrument,
    charge_book,
)
from cobro_inmediato.credentials import (
    TABLE_NAME_VARIABLE,
    CredentialError,
    CredentialKind,
    credential_vault,
)
from cobro_inmediato.store_auth import HEADER_ID, HEADER_SIGNATURE, HEADER_TIMESTAMP, STORE_ID
from local_adapter.events import HttpRequest
from local_adapter.server import HttpResponse, LocalApi
from pey_client import FakePayment, FakePaymentError, FakePeyApi, from_centavos, pey_mode
from pey_client.factory import MODE_FAKE
from pey_client.fake import default_fake_api

logger = logging.getLogger("local_adapter")

STATUS_PATH = "/_fake-pey"
PAYMENTS_PATH = "/_fake-pey/payments"

MAX_BODY_BYTES = 4096
MAX_WEBHOOKS = 5
_MAX_ORDER_ID = 64
_FIELDS = frozenset({"order_id", "store_id", "amount", "webhooks"})
_CENTAVOS = Decimal("0.01")


class _Refused(Exception):  # noqa: N818 - an answer on its way out, not an error type
    def __init__(self, status: HTTPStatus, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class _Order:
    order_id: str
    store_id: str | None
    amount: Decimal | None
    webhooks: int


def install_payment_simulator(api: LocalApi) -> bool:
    """Add the ``/_fake-pey`` paths to a local API, if this process uses the fake Pey."""
    if pey_mode() != MODE_FAKE:
        return False
    simulator = PaymentSimulator(api, default_fake_api())
    api.add_local_route("GET", STATUS_PATH, simulator.status)
    api.add_local_route("POST", PAYMENTS_PATH, simulator.pay)
    return True


class PaymentSimulator:
    """Pays an order's charge at the fake Pey and delivers the webhook Pey would send."""

    def __init__(self, api: LocalApi, pey: FakePeyApi) -> None:
        self._api = api
        self._pey = pey

    def status(self, request: HttpRequest) -> HttpResponse:
        return _json(HTTPStatus.OK, {"pey_mode": MODE_FAKE})

    def pay(self, request: HttpRequest) -> HttpResponse:
        try:
            _require_json(request)
            return _json(HTTPStatus.OK, self._pay(_order(request.body)))
        except _Refused as refused:
            return _json(
                refused.status, {"error": {"code": refused.code, "message": refused.message}}
            )

    def _pay(self, order: _Order) -> dict[str, Any]:
        charge = _charge_of(order)
        instrument = charge.current_instrument
        if instrument is None or instrument.state != STATE_ACTIVE:
            raise _Refused(
                HTTPStatus.CONFLICT,
                "nothing_to_pay",
                "The charge has nothing a buyer could pay yet.",
            )
        try:
            payment = self._pay_instrument(instrument, order.amount)
        except FakePaymentError as error:
            # The fake's own words: "the QR has expired", "already paid". No request data.
            raise _Refused(
                HTTPStatus.CONFLICT, "not_payable", f"Pey would not take it: {error}."
            ) from None

        webhook_id = f"msg_fake_{secrets.token_hex(12)}"
        body = payment.webhook_body()
        answers = [self._deliver(charge.store_id, webhook_id, body) for _ in range(order.webhooks)]
        logger.info(
            "Simulated a %s payment for order %s of %s: transaction %s, webhook answers %s.",
            instrument.method,
            charge.order_id,
            charge.store_id,
            payment.transaction_id,
            answers,
        )
        return {
            "order_id": charge.order_id,
            "store_id": charge.store_id,
            "charge_id": charge.charge_id,
            "charge_status": charge.status,
            "method": instrument.method,
            "amount": f"{payment.amount:.2f}",
            "charge_amount": f"{from_centavos(charge.amount_centavos):.2f}",
            "transaction_id": payment.transaction_id,
            "webhook_id": webhook_id,
            "webhooks": answers,
        }

    def _pay_instrument(self, instrument: Instrument, amount: Decimal | None) -> FakePayment:
        if instrument.method == METHOD_QR and instrument.qr_id is not None:
            return self._pey.pay_qr(instrument.qr_id, amount=amount)
        if amount is not None:
            raise _Refused(
                HTTPStatus.BAD_REQUEST,
                "amount_not_adjustable",
                "Only a QR can be paid with another amount: Pey fixes it for the others.",
            )
        if instrument.method == METHOD_PUSH and instrument.transaction_id is not None:
            return self._pey.pay_push(instrument.transaction_id)
        if instrument.method == METHOD_LINK and instrument.link_id is not None:
            return self._pey.pay_link(instrument.link_id)
        raise _Refused(
            HTTPStatus.CONFLICT, "nothing_to_pay", "The charge has nothing a buyer could pay yet."
        )

    def _deliver(self, store_id: str, webhook_id: str, body: bytes) -> int:
        """Send the event to the webhook route as Pey does. Returns the status it answered.

        The secret is read where it is used, for this one signature, as the route itself
        reads it to verify.
        """
        now = datetime.now(UTC)
        try:
            signature = Webhook(
                credential_vault().get(store_id, CredentialKind.PEY_WEBHOOK_SECRET).reveal()
            ).sign(webhook_id, now, body)
        except CredentialError:
            raise _Refused(
                HTTPStatus.CONFLICT,
                "no_webhook_secret",
                "The payment was made, but the store has no Pey webhook secret to sign with.",
            ) from None
        answer = self._api.handle(
            HttpRequest(
                method="POST",
                path=f"/v1/pey/webhooks/{store_id}",
                query_string="",
                headers=(
                    ("Content-Type", "application/json"),
                    ("User-Agent", "fake-pey"),
                    (HEADER_ID, webhook_id),
                    (HEADER_TIMESTAMP, str(int(now.timestamp()))),
                    (HEADER_SIGNATURE, signature),
                ),
                body=body,
                source_ip="127.0.0.1",
            )
        )
        return answer.status


# --- Helpers -----------------------------------------------------------------


def _require_json(request: HttpRequest) -> None:
    """Refuse what a web page could send to this port from a developer's browser.

    A form or a plain ``fetch`` cannot say ``application/json`` without the browser asking
    first, and nothing here answers that question.
    """
    content_type = next(
        (value for name, value in request.headers if name.lower() == "content-type"), ""
    )
    if content_type.split(";", 1)[0].strip().lower() != "application/json":
        raise _Refused(
            HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
            "not_json",
            "Send the request with Content-Type: application/json.",
        )


def _order(body: bytes) -> _Order:
    """What the request asks for, or the reason it cannot be understood."""
    if len(body) > MAX_BODY_BYTES:
        raise _invalid("The body is too large.")
    try:
        decoded = json.loads(body)
    except ValueError:
        decoded = None
    if not isinstance(decoded, dict) or not decoded.keys() <= _FIELDS:
        raise _invalid(f"Send a JSON object with: {', '.join(sorted(_FIELDS))}.")

    order_id = decoded.get("order_id")
    if isinstance(order_id, int) and not isinstance(order_id, bool):
        order_id = str(order_id)
    if not isinstance(order_id, str) or not 0 < len(order_id) <= _MAX_ORDER_ID:
        raise _invalid("order_id is required: the number of the store's order.")

    store_id = decoded.get("store_id")
    if store_id is not None and not (isinstance(store_id, str) and STORE_ID.fullmatch(store_id)):
        raise _invalid("store_id is not a store id.")

    webhooks = decoded.get("webhooks", 1)
    if isinstance(webhooks, bool) or not isinstance(webhooks, int):
        raise _invalid("webhooks is a number.")
    if not 0 <= webhooks <= MAX_WEBHOOKS:
        raise _invalid(f"webhooks is between 0 and {MAX_WEBHOOKS}.")

    return _Order(order_id, store_id, _amount(decoded.get("amount")), webhooks)


def _amount(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        amount = Decimal(value) if isinstance(value, str) else None
    except InvalidOperation:
        amount = None
    if (
        amount is None
        or not amount.is_finite()
        or amount <= 0
        or amount != amount.quantize(_CENTAVOS)
    ):
        raise _invalid('amount is text in pesos with at most two decimals, like "149.00".')
    return amount


def _charge_of(order: _Order) -> Charge:
    store_ids = [order.store_id] if order.store_id else _stores_with_order(order.order_id)
    if len(store_ids) > 1:
        raise _Refused(
            HTTPStatus.CONFLICT,
            "several_stores",
            "Several stores have an order with this number. Say which with store_id: "
            + ", ".join(sorted(store_ids)),
        )
    charge = charge_book().for_order(store_ids[0], order.order_id) if store_ids else None
    if charge is None:
        raise _Refused(
            HTTPStatus.NOT_FOUND,
            "no_charge",
            "No charge was created for this order. Place it with CoDi as the payment method.",
        )
    return charge


def _stores_with_order(order_id: str) -> list[str]:
    """The stores that have claimed a charge for an order with this number.

    A scan of the whole table: fine for the table of a development machine, and a reason
    for this to stay out of the deployed backend.
    """
    dynamodb = boto3.client("dynamodb")
    pages = dynamodb.get_paginator("scan").paginate(
        TableName=os.environ[TABLE_NAME_VARIABLE],
        FilterExpression="begins_with(pk, :orders) AND sk = :order",
        ExpressionAttributeValues={":orders": {"S": "ORDER#"}, ":order": {"S": "ORDER"}},
        ProjectionExpression="pk",
        ConsistentRead=True,
    )
    found = []
    for page in pages:
        for item in page["Items"]:
            _, store_id, its_order_id = item["pk"]["S"].split("#", 2)
            if its_order_id == order_id:
                found.append(store_id)
    return found


def _invalid(message: str) -> _Refused:
    return _Refused(HTTPStatus.BAD_REQUEST, "invalid_request", message)


def _json(status: HTTPStatus, payload: dict[str, Any]) -> HttpResponse:
    return HttpResponse(
        status=status,
        headers=(("Content-Type", "application/json"),),
        body=json.dumps(payload).encode("utf-8"),
    )
