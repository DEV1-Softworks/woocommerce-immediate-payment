"""Turns Pey's JSON responses into the models.

Pey's response schemas mark no field as required, so each parser insists on the fields the
backend acts on and tolerates the absence of the rest. A field that is present with the
wrong type is an error. Errors name the field, never its value.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from pey_client.errors import PeyProtocolError
from pey_client.models import (
    CodiQr,
    PaymentLink,
    PaymentLinkDetails,
    PaymentLinkPayment,
    PushNotification,
    Transaction,
    TransactionPage,
)


def codi_qr(operation: str, payload: Any) -> CodiQr:
    body = _object(operation, payload, "response")
    return CodiQr(
        id=_text(operation, body, "id"),
        qr_string=_text(operation, body, "qrString"),
    )


def push_notification(operation: str, payload: Any) -> PushNotification:
    body = _object(operation, payload, "response")
    return PushNotification(
        transaction_id=_text(operation, body, "transactionId"),
        codi_id=_optional_text(operation, body, "codiId"),
    )


def payment_link(operation: str, payload: Any) -> PaymentLink:
    body = _object(operation, payload, "response")
    url = _text(operation, body, "url")
    if not url.startswith("https://"):
        # The buyer's browser is sent to this URL.
        raise PeyProtocolError(operation, "url is not an HTTPS URL")
    return PaymentLink(id=_text(operation, body, "id"), url=url)


def transaction(operation: str, payload: Any) -> Transaction:
    body = _object(operation, payload, "transaction")
    breakdown = _optional_object(operation, body, "amountBreakdown")
    metadata = _optional_object(operation, body, "metadata")
    return Transaction(
        id=_text(operation, body, "id"),
        status=_text(operation, body, "status"),
        amount=_amount(operation, body, "amount"),
        base_amount=_optional_amount(operation, breakdown, "base"),
        currency=_optional_text(operation, body, "currency"),
        payment_method=_optional_text(operation, body, "paymentMethod"),
        payable_type=_optional_text(operation, body, "payableType"),
        payable_id=_optional_text(operation, body, "payableId"),
        date_created=_optional_timestamp(operation, body, "dateCreated"),
        date_paid=_optional_timestamp(operation, body, "datePaid"),
        tracking_key=_optional_text(operation, metadata, "trackingKey"),
        external_metadata=_strings(_optional_object(operation, metadata, "externalMetadata")),
    )


def transaction_page(operation: str, payload: Any) -> TransactionPage:
    body = _object(operation, payload, "response")
    return TransactionPage(
        items=tuple(transaction(operation, item) for item in _list(operation, body, "items")),
        next_token=_optional_text(operation, body, "nextToken"),
    )


def payment_link_details(operation: str, payload: Any) -> PaymentLinkDetails:
    body = _object(operation, payload, "response")
    return PaymentLinkDetails(
        id=_text(operation, body, "id"),
        status=_text(operation, body, "status"),
        amount=_amount(operation, body, "amount"),
        remaining_amount=_optional_amount(operation, body, "remainingAmount"),
        client_reference_id=_optional_text(operation, body, "clientReferenceId"),
        metadata=_strings(_optional_object(operation, body, "metadata")),
        payments=tuple(
            _payment_link_payment(operation, item)
            for item in _list(operation, body, "transactions", required=False)
        ),
    )


def _payment_link_payment(operation: str, payload: Any) -> PaymentLinkPayment:
    body = _object(operation, payload, "transaction")
    breakdown = _optional_object(operation, body, "amountBreakdown")
    return PaymentLinkPayment(
        transaction_id=_text(operation, body, "transactionId"),
        amount=_amount(operation, body, "amount"),
        base_amount=_optional_amount(operation, breakdown, "base"),
        payment_method=_optional_text(operation, body, "paymentMethod"),
        date_paid=_optional_timestamp(operation, body, "datePaid"),
    )


def _object(operation: str, value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise PeyProtocolError(operation, f"{name} is not a JSON object")
    return value


def _optional_object(
    operation: str, parent: Mapping[str, Any] | None, key: str
) -> Mapping[str, Any] | None:
    value = None if parent is None else parent.get(key)
    return None if value is None else _object(operation, value, key)


def _list(
    operation: str, parent: Mapping[str, Any], key: str, *, required: bool = True
) -> list[Any]:
    value = parent.get(key)
    if value is None and not required:
        return []
    if not isinstance(value, list):
        raise PeyProtocolError(operation, f"{key} is not a JSON array")
    return value


def _text(operation: str, parent: Mapping[str, Any], key: str) -> str:
    value = _optional_text(operation, parent, key)
    if not value:
        raise PeyProtocolError(operation, f"{key} is missing")
    return value


def _optional_text(operation: str, parent: Mapping[str, Any] | None, key: str) -> str | None:
    value = None if parent is None else parent.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise PeyProtocolError(operation, f"{key} is not a string")
    return value


def _amount(operation: str, parent: Mapping[str, Any], key: str) -> Decimal:
    value = _optional_amount(operation, parent, key)
    if value is None:
        raise PeyProtocolError(operation, f"{key} is missing")
    return value


def _optional_amount(operation: str, parent: Mapping[str, Any] | None, key: str) -> Decimal | None:
    value = None if parent is None else parent.get(key)
    if value is None:
        return None
    return _number(operation, value, key)


def _number(operation: str, value: Any, key: str) -> Decimal:
    # bool is an int in Python, and true is not an amount.
    if isinstance(value, bool) or not isinstance(value, int | Decimal):
        raise PeyProtocolError(operation, f"{key} is not a number")
    number = Decimal(value)
    if not number.is_finite():
        raise PeyProtocolError(operation, f"{key} is not a finite number")
    return number


def _optional_timestamp(
    operation: str, parent: Mapping[str, Any] | None, key: str
) -> datetime | None:
    value = None if parent is None else parent.get(key)
    if value is None:
        return None
    seconds = _number(operation, value, key)
    try:
        return datetime.fromtimestamp(float(seconds), tz=UTC)
    except (OverflowError, OSError, ValueError):
        raise PeyProtocolError(operation, f"{key} is not a Unix timestamp") from None


def _strings(pairs: Mapping[str, Any] | None) -> dict[str, str]:
    """Keep the string values: Pey documents that it returns every value as a string."""
    if pairs is None:
        return {}
    return {key: value for key, value in pairs.items() if isinstance(value, str)}
