"""A stand-in for the Pey API that runs inside the process and moves no money.

Pey has no sandbox, so local development, the automated suites and demos use this instead.
``FakePeyApi`` answers the same HTTP requests ``api.pey.mx`` does, following Pey's OpenAPI
description (the contract tests hold it to that), and ``FakePeyClient`` is the real client
wired to it: requests are built, sent and parsed by exactly the code that runs in
production.

Payments do not happen on their own. A test or a developer calls ``pay_qr``, ``pay_push``
or ``pay_link`` to play the payer, and gets back a ``FakePayment`` that knows the webhook
Pey would send about it. Sending it is the caller's business: the fake signs nothing.

Its state lives in memory, and also in a file when it is given one, so that the QRs of a
local backend outlive a restart of it, as they would at Pey.

Two API key prefixes select a behaviour, so failures can be exercised end to end:
``invalid…`` is rejected like a revoked key, and ``nocodi…`` is a key without CoDi enabled.
"""

import base64
import binascii
import dataclasses
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any, ClassVar

import httpx

from pey_client import _json
from pey_client.client import PeyClient
from pey_client.errors import PeyError
from pey_client.models import (
    PAYABLE_CODI_PUSH,
    PAYABLE_CODI_QR,
    PAYABLE_PAYMENT_LINK,
    TRANSACTION_PAID,
    TRANSACTION_PENDING,
)

logger = logging.getLogger("pey_client")

INVALID_KEY_PREFIX = "invalid"
NO_CODI_KEY_PREFIX = "nocodi"
# Where the fake of this process keeps its state between restarts, if anywhere.
STATE_FILE_VARIABLE = "FAKE_PEY_STATE_FILE"
_STATE_VERSION = 1
_STATE_TIMES = frozenset({"expires_at", "date_created", "date_paid"})
_STATE_AMOUNTS = frozenset({"amount", "base", "fee"})

PAGE_SIZE = 80
_MIN_EXPIRATION = 360
_MAX_CONCEPT = 40
_MAX_PUSH_AMOUNT = Decimal(1_000_000)
_MAX_CLIENT_REFERENCE = 255
_REFERENCE = re.compile(r"[0-9]{1,7}")
_PHONE_NUMBER = re.compile(r"[0-9]{10}")
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_IDC_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
# What Pey's examples show for a payer the fake invents: no real account behind it.
_FAKE_PAYER = {"clabe": "000000000000000000", "bankCode": 40012, "accountType": 40}


class FakePaymentError(PeyError):
    """The simulated payer could not pay: unknown, expired or already paid resource."""


@dataclass(frozen=True, slots=True)
class FakePayment:
    """A payment the fake just made up, with what a Pey webhook would say about it."""

    transaction_id: str
    api_key_id: str
    payable_type: str
    payable_id: str
    amount: Decimal
    date_paid: datetime
    concept: str | None = None
    reference: str | None = None
    metadata: Mapping[str, str] = field(default_factory=dict)
    payment_method: str = "CODI"
    tracking_key: str | None = None
    # A payment link's own reference, which its event repeats.
    client_reference_id: str | None = None

    def webhook_event(self) -> dict[str, object]:
        """The event Pey would send about this payment, with amounts as ``Decimal``.

        TODO(pey-docs): Pey publishes no schema for its events (known gap 6). The fields
        are the ones its prose names; the payer is made up, like everything else here.
        """
        paid_at = _timestamp(self.date_paid)
        payer: dict[str, object] = (
            {**_FAKE_PAYER, "trackingKey": self.tracking_key}
            if self.payment_method == "CODI"
            else {}
        )
        if self.payable_type == PAYABLE_PAYMENT_LINK:
            event: dict[str, object] = {
                "type": "payment_link.status_updated",
                "apiKeyId": self.api_key_id,
                "paymentLinkId": self.payable_id,
                "status": "PAID",
                "remainingAmount": Decimal(0),
                "transactions": [
                    {
                        "transactionId": self.transaction_id,
                        "paymentMethod": self.payment_method,
                        "datePaid": paid_at,
                        "amount": self.amount,
                        "metadata": {**payer, "externalMetadata": dict(self.metadata)},
                    }
                ],
            }
            if self.client_reference_id is not None:
                event["clientReferenceId"] = self.client_reference_id
            return event
        event = {
            "type": "codi.qr.payment_received",
            "amount": self.amount,
            "apiKeyId": self.api_key_id,
            "codiQrId": self.payable_id,
            "concept": self.concept,
            "datePaid": paid_at,
            "numRef": self.reference,
            "transactionId": self.transaction_id,
            "metadata": {**payer, "externalMetadata": dict(self.metadata)},
        }
        if self.payable_type == PAYABLE_CODI_PUSH:
            event["type"] = "codi.pn.payment_received"
            del event["codiQrId"]
        return event

    def webhook_body(self) -> bytes:
        """``webhook_event`` as the bytes Pey would sign and send."""
        return _json.dumps(self.webhook_event()).encode()


@dataclass(slots=True)
class _Qr:
    id: str
    account: str
    amount: Decimal
    concept: str | None
    reference: str
    expires_at: datetime | None
    metadata: dict[str, str]


@dataclass(slots=True)
class _Link:
    id: str
    account: str
    amount: Decimal
    success_url: str
    back_url: str
    client_reference_id: str | None
    metadata: dict[str, str]
    date_created: datetime
    status: str = "PENDING"
    transaction_ids: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _Transaction:
    id: str
    account: str
    status: str
    base: Decimal
    payable_type: str
    payable_id: str
    date_created: datetime
    fee: Decimal = Decimal(0)
    payment_method: str = "CODI"
    description: str | None = None
    reference: str | None = None
    expires_at: datetime | None = None
    date_paid: datetime | None = None
    tracking_key: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)


class _Rejected(Exception):  # noqa: N818 - control flow inside the fake, not an error type
    def __init__(self, status: int, error_type: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.error_type = error_type
        self.message = message


def _utc_now() -> datetime:
    return datetime.now(UTC)


class FakePeyApi:
    """The state and the behaviour of the pretend Pey. Safe to share between threads.

    With a ``state_file``, what was created and what was paid is read from it at the start
    and written to it after every change. The file holds no API key, only the made-up
    account id that stands for one, and no phone number.
    """

    def __init__(
        self, *, now: Callable[[], datetime] = _utc_now, state_file: Path | None = None
    ) -> None:
        self._now = now
        self._lock = threading.RLock()
        self._qrs: dict[str, _Qr] = {}
        self._links: dict[str, _Link] = {}
        self._transactions: dict[str, _Transaction] = {}
        self._failures: deque[httpx.Response] = deque()
        # "METHOD /path" of every request received, for tests that count calls.
        self.calls: list[str] = []
        self._state_file = state_file
        self._load()

    # --- Playing the payer -----------------------------------------------------

    def pay_qr(self, qr_id: str, *, amount: Decimal | None = None) -> FakePayment:
        """Pay a QR. Like the real thing, it can be paid again until it expires.

        ``amount`` overrides the QR's amount, to exercise a payment that does not match.
        """
        with self._lock:
            qr = self._qrs.get(qr_id)
            if qr is None:
                raise FakePaymentError("no such QR")
            now = self._now()
            if qr.expires_at is not None and now >= qr.expires_at:
                raise FakePaymentError("the QR has expired")
            paid = qr.amount if amount is None else amount
            if paid <= 0:
                raise FakePaymentError("an open-amount QR needs the amount to pay")
            transaction = _Transaction(
                id=_ulid(now),
                account=qr.account,
                status=TRANSACTION_PAID,
                base=paid,
                payable_type=PAYABLE_CODI_QR,
                payable_id=qr.id,
                date_created=now,
                description=qr.concept,
                reference=qr.reference,
                date_paid=now,
                tracking_key=_digits(10),
                metadata=dict(qr.metadata),
            )
            self._transactions[transaction.id] = transaction
            self._save()
            return _payment(transaction)

    def pay_push(self, transaction_id: str) -> FakePayment:
        """Accept a payment request in the payer's banking app."""
        with self._lock:
            transaction = self._transactions.get(transaction_id)
            if transaction is None or transaction.payable_type != PAYABLE_CODI_PUSH:
                raise FakePaymentError("no such push request")
            if transaction.status == TRANSACTION_PAID:
                raise FakePaymentError("the push request was already paid")
            now = self._now()
            if transaction.expires_at is not None and now >= transaction.expires_at:
                raise FakePaymentError("the push request has expired")
            transaction.status = TRANSACTION_PAID
            transaction.date_paid = now
            transaction.tracking_key = _digits(10)
            self._save()
            return _payment(transaction)

    def pay_link(
        self, link_id: str, *, payment_method: str = "CODI", fee: Decimal = Decimal(0)
    ) -> FakePayment:
        """Pay a payment link in full. A card payment may add a ``fee`` for the payer."""
        with self._lock:
            link = self._links.get(link_id)
            if link is None:
                raise FakePaymentError("no such payment link")
            if link.status == "PAID":
                raise FakePaymentError("the payment link was already paid")
            now = self._now()
            transaction = _Transaction(
                id=_ulid(now),
                account=link.account,
                status=TRANSACTION_PAID,
                base=link.amount,
                fee=fee,
                payment_method=payment_method,
                payable_type=PAYABLE_PAYMENT_LINK,
                payable_id=link.id,
                date_created=now,
                date_paid=now,
                tracking_key=_digits(10) if payment_method == "CODI" else None,
                metadata=dict(link.metadata),
            )
            self._transactions[transaction.id] = transaction
            link.status = "PAID"
            link.transaction_ids.append(transaction.id)
            self._save()
            return _payment(transaction, client_reference_id=link.client_reference_id)

    # --- Misbehaving on purpose ------------------------------------------------

    def fail_next(self, status: int, error_type: str, *, retry_after: int | None = None) -> None:
        """Answer the next authenticated request with this error instead of handling it."""
        headers = {} if retry_after is None else {"Retry-After": str(retry_after)}
        with self._lock:
            self._failures.append(
                _error_response(status, error_type, "Injected failure", headers=headers)
            )

    def reset(self) -> None:
        with self._lock:
            self._qrs.clear()
            self._links.clear()
            self._transactions.clear()
            self._failures.clear()
            self.calls.clear()
            self._save()

    # --- Outliving a restart ---------------------------------------------------

    def _load(self) -> None:
        """Take up the state a previous process left. A file that cannot be used is ignored."""
        if self._state_file is None or not self._state_file.exists():
            return
        try:
            state = json.loads(self._state_file.read_text(encoding="utf-8"))
            if state["version"] != _STATE_VERSION:
                raise ValueError("unknown version")  # noqa: TRY301 - handled just below
            qrs = [_Qr(**_revived(fields)) for fields in state["qrs"]]
            links = [_Link(**_revived(fields)) for fields in state["links"]]
            transactions = [_Transaction(**_revived(fields)) for fields in state["transactions"]]
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
            logger.warning("The fake Pey could not read its state file and starts empty.")
            return
        self._qrs = {qr.id: qr for qr in qrs}
        self._links = {link.id: link for link in links}
        self._transactions = {transaction.id: transaction for transaction in transactions}

    def _save(self) -> None:
        """Write the state next to the old one and swap them, so a reader never sees half."""
        if self._state_file is None:
            return
        state = {
            "version": _STATE_VERSION,
            "qrs": [_plain(qr) for qr in self._qrs.values()],
            "links": [_plain(link) for link in self._links.values()],
            "transactions": [_plain(transaction) for transaction in self._transactions.values()],
        }
        scratch = self._state_file.with_name(self._state_file.name + ".tmp")
        try:
            scratch.write_text(json.dumps(state), encoding="utf-8")
            scratch.replace(self._state_file)
        except OSError:
            # Still right for as long as this process lives, which is all it was before.
            logger.warning("The fake Pey could not write its state file.")

    # --- HTTP ------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer a request the way ``api.pey.mx`` would. Plugs into ``MockTransport``."""
        with self._lock:
            self.calls.append(f"{request.method} {request.url.path}")
            api_key = _bearer(request)
            if api_key is None or api_key.startswith(INVALID_KEY_PREFIX):
                # TODO(pey-docs): the real response for a bad key is undocumented (known
                # gap 1). This is what an API Gateway authorizer answers.
                return httpx.Response(401, json={"message": "Unauthorized"})
            if self._failures:
                return self._failures.popleft()
            try:
                status, payload = self._route(request, api_key)
            except _Rejected as rejected:
                return _error_response(rejected.status, rejected.error_type, rejected.message)
            return _json_response(status, payload)

    def _route(self, request: httpx.Request, api_key: str) -> tuple[int, object]:  # noqa: PLR0911
        account = _account(api_key)
        segments = [part for part in request.url.path.split("/") if part]
        match request.method, segments:
            case "POST", ["codi", "qr"]:
                return 201, self._create_qr(account, api_key, _body(request))
            case "POST", ["codi", "pn"]:
                return 200, self._create_push(account, api_key, _body(request))
            case "POST", ["payment-link", "create"]:
                body = _body(request, error_type="REQUEST_PARSING_ERROR")
                return 200, self._create_link(account, body)
            case "GET", ["payment-link", link_id]:
                return 200, self._get_link(account, link_id)
            case "GET", ["transaction", "api-key"]:
                mine = [t for t in self._transactions.values() if t.account == account]
                return 200, self._page(request, mine, with_payable=True)
            case "GET", ["transaction", "codi", "qr", qr_id]:
                qr = self._qrs.get(qr_id)
                if qr is None or qr.account != account:
                    raise _Rejected(404, "NOT_FOUND", "CoDi QR not found")
                paid = [
                    t
                    for t in self._transactions.values()
                    if t.payable_type == PAYABLE_CODI_QR and t.payable_id == qr_id
                ]
                return 200, self._page(request, paid, with_payable=False)
            case "GET", ["transaction", transaction_id]:
                transaction = self._transactions.get(transaction_id)
                if transaction is None or transaction.account != account:
                    raise _Rejected(404, "NOT_FOUND", "Transaction not found")
                return 200, _transaction_json(transaction, with_payable=True)
        raise _Rejected(404, "NOT_FOUND", "Not found")

    def _create_qr(self, account: str, api_key: str, body: Mapping[str, Any]) -> object:
        amount = _number(body.get("amount"))
        if amount is None or amount < 0:
            raise _Rejected(
                400, "INVALID_AMOUNT", "Amount must be a number greater than or equal to 0"
            )
        expiration = _integer(body.get("expiration", 0))
        if expiration is None or (expiration != 0 and expiration < _MIN_EXPIRATION):
            raise _Rejected(
                400,
                "INVALID_PARAMETER",
                "Expiration must be 0 (no expiration) or at least 360 seconds (6 minutes)",
            )
        concept = body.get("concept")
        if concept is not None and (not isinstance(concept, str) or len(concept) > _MAX_CONCEPT):
            raise _Rejected(400, "INVALID_PARAMETER", "Concept must be up to 40 characters")
        reference = _reference(body)
        metadata = _metadata(body)
        _require_codi(api_key)

        now = self._now()
        qr = _Qr(
            id="".join(secrets.choice(_IDC_ALPHABET) for _ in range(10)),
            account=account,
            amount=amount,
            concept=concept,
            reference=reference,
            expires_at=now + timedelta(seconds=expiration) if expiration else None,
            metadata=metadata,
        )
        self._qrs[qr.id] = qr
        self._save()
        # Shaped like a CoDi payload, and marked so that nobody mistakes it for a real one.
        qr_string = _json.dumps({"TYP": 20, "v": "01", "ic": 0, "IDC": qr.id, "fake": True})
        return {"id": qr.id, "qrString": qr_string}

    def _create_push(self, account: str, api_key: str, body: Mapping[str, Any]) -> object:
        phone_number = body.get("phoneNumber")
        if phone_number is None:
            raise _Rejected(400, "INCOMPLETE_PARAMETERS", "Missing phoneNumber")
        if not isinstance(phone_number, str) or not _PHONE_NUMBER.fullmatch(phone_number):
            raise _Rejected(400, "INVALID_PARAMETER", "phoneNumber must be a 10-digit string")
        amount = _number(body.get("amount"))
        if amount is None or not 0 < amount <= _MAX_PUSH_AMOUNT:
            raise _Rejected(400, "INVALID_AMOUNT", "Amount must be a number greater than 0")
        expiration = _integer(body.get("expiration", _MIN_EXPIRATION))
        if expiration is None or expiration < _MIN_EXPIRATION:
            raise _Rejected(400, "INVALID_PARAMETER", "Expiration must be at least 360 seconds")
        concept = body.get("concept")
        if concept is not None and not isinstance(concept, str):
            raise _Rejected(400, "INVALID_PARAMETER", "Concept must be a string")
        reference = _reference(body)
        metadata = _metadata(body)
        _require_codi(api_key)

        now = self._now()
        transaction = _Transaction(
            id=_ulid(now),
            account=account,
            status=TRANSACTION_PENDING,
            base=amount,
            payable_type=PAYABLE_CODI_PUSH,
            # TODO(pey-docs): what payableId holds for a push is undocumented (known gap 8).
            payable_id=_ulid(now),
            date_created=now,
            description=concept,
            reference=reference,
            expires_at=now + timedelta(seconds=expiration),
            metadata=metadata,
        )
        self._transactions[transaction.id] = transaction
        self._save()
        return {"transactionId": transaction.id, "codiId": _digits(20)}

    def _create_link(self, account: str, body: Mapping[str, Any]) -> object:
        success_url = body.get("successUrl")
        back_url = body.get("backUrl")
        if body.get("amount") is None or success_url is None or back_url is None:
            raise _Rejected(
                400, "INCOMPLETE_PARAMETERS", "Missing amount, successUrl or backUrl in request."
            )
        if not all(
            isinstance(url, str) and url.startswith("https://") for url in (success_url, back_url)
        ):
            raise _Rejected(400, "INVALID_URL", "Success URL and back URL must use HTTPS")
        amount = _number(body.get("amount"))
        if amount is None or amount <= 0:
            raise _Rejected(400, "INVALID_AMOUNT", "Amount must be greater than 0")
        if not isinstance(body.get("hasTip", False), bool):
            raise _Rejected(400, "INVALID_HAS_TIP", "Tip must be a boolean")
        client_reference_id = body.get("clientReferenceId")
        if client_reference_id is not None and (
            not isinstance(client_reference_id, str)
            or len(client_reference_id) > _MAX_CLIENT_REFERENCE
        ):
            raise _Rejected(
                400,
                "INVALID_CLIENT_REFERENCE_ID",
                "Client reference ID must be a string and up to 255 characters",
            )
        metadata = _metadata(body, error_type="REQUEST_PARSING_ERROR")

        now = self._now()
        link = _Link(
            id=_ulid(now),
            account=account,
            amount=amount,
            success_url=success_url,
            back_url=back_url,
            client_reference_id=client_reference_id,
            metadata=metadata,
            date_created=now,
        )
        self._links[link.id] = link
        self._save()
        return {"id": link.id, "url": f"https://app.pey.mx/payment-link/{link.id}"}

    def _get_link(self, account: str, link_id: str) -> object:
        link = self._links.get(link_id)
        if link is None:
            raise _Rejected(404, "NOT_FOUND", "Payment link not found")
        if link.account != account:
            raise _Rejected(
                403, "FORBIDDEN", "You do not have permission to access this payment link"
            )
        payments = [self._transactions[transaction_id] for transaction_id in link.transaction_ids]
        payload: dict[str, object] = {
            "id": link.id,
            "amount": link.amount,
            "status": link.status,
            "successUrl": link.success_url,
            "backUrl": link.back_url,
            "hasTip": False,
            "paymentMethods": ["CODI"],
            "dateCreated": _timestamp(link.date_created),
            "isMultiplePayments": False,
            "remainingAmount": Decimal(0) if link.status == "PAID" else link.amount,
            "transactionCount": len(payments),
            "transactions": [
                {
                    "transactionId": payment.id,
                    "paymentMethod": payment.payment_method,
                    "datePaid": _timestamp(payment.date_paid or payment.date_created),
                    "amount": payment.base + payment.fee,
                    "amountBreakdown": _breakdown(payment),
                    "applicationFee": None,
                    "metadata": {"externalMetadata": dict(payment.metadata)},
                }
                for payment in payments
            ],
        }
        if link.client_reference_id is not None:
            payload["clientReferenceId"] = link.client_reference_id
        if link.metadata:
            payload["metadata"] = dict(link.metadata)
        return payload

    def _page(
        self, request: httpx.Request, transactions: list[_Transaction], *, with_payable: bool
    ) -> object:
        start = _page_start(request.url.params.get("nextToken"))
        # Newest first. ULIDs sort by creation time.
        ordered = sorted(transactions, key=lambda item: item.id, reverse=True)
        end = start + PAGE_SIZE
        return {
            "items": [
                _transaction_json(item, with_payable=with_payable) for item in ordered[start:end]
            ],
            "nextToken": _page_token(end) if end < len(ordered) else None,
        }


class FakePeyClient(PeyClient):
    """The Pey client talking to a ``FakePeyApi`` instead of the network."""

    mode: ClassVar[str] = "fake"

    def __init__(
        self,
        api_key: str,
        *,
        api: FakePeyApi | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.api = api if api is not None else default_fake_api()
        super().__init__(
            api_key, transport=httpx.MockTransport(self.api.handle), sleep=sleep, clock=clock
        )


@cache
def default_fake_api() -> FakePeyApi:
    """The fake shared by every ``FakePeyClient`` of this process.

    Charges created through one client have to be visible to the next one, the way they
    would be at Pey. The state is gone when the process ends, unless ``FAKE_PEY_STATE_FILE``
    names a file to keep it in.
    """
    state_file = os.environ.get(STATE_FILE_VARIABLE, "").strip()
    return FakePeyApi(state_file=Path(state_file) if state_file else None)


# --- Helpers -------------------------------------------------------------------


def _bearer(request: httpx.Request) -> str | None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return token if scheme == "Bearer" and token else None


def _account(api_key: str) -> str:
    """A stable stand-in for Pey's ``apiKeyId``. The key itself is never kept."""
    digest = hashlib.sha256(api_key.encode()).digest()
    return "01FAKEKEY" + "".join(_CROCKFORD[byte % 32] for byte in digest[:17])


def _body(request: httpx.Request, *, error_type: str = "INVALID_REQUEST") -> Mapping[str, Any]:
    try:
        body = _json.loads(request.content)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise _Rejected(400, error_type, "Invalid JSON body")
    return body


def _require_codi(api_key: str) -> None:
    if api_key.startswith(NO_CODI_KEY_PREFIX):
        raise _Rejected(400, "INVALID_STATE", "API key does not have CoDi enabled")


def _number(value: object) -> Decimal | None:
    """A JSON number as ``Decimal``, or ``None`` for anything else. ``true`` is not one."""
    if isinstance(value, bool) or not isinstance(value, int | Decimal):
        return None
    number = Decimal(value)
    return number if number.is_finite() else None


def _integer(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _reference(body: Mapping[str, Any]) -> str:
    reference = body.get("numRef", "0")
    if not isinstance(reference, str) or not _REFERENCE.fullmatch(reference):
        raise _Rejected(400, "INVALID_PARAMETER", "numRef must be 1 to 7 digits")
    return reference


def _metadata(body: Mapping[str, Any], *, error_type: str = "INVALID_PARAMETER") -> dict[str, str]:
    """Apply Pey's metadata limits and store every value as a string, as Pey does."""
    metadata = body.get("metadata")
    if metadata is None:
        return {}
    valid = (
        isinstance(metadata, dict)
        and len(metadata) <= 50  # noqa: PLR2004
        and all(len(key) <= 40 for key in metadata)  # noqa: PLR2004
        and all(
            value is None or isinstance(value, str | bool | int | Decimal)
            for value in metadata.values()
        )
    )
    if not valid:
        raise _Rejected(400, error_type, "Invalid metadata")
    stored = {key: _metadata_text(value) for key, value in metadata.items()}
    if any(len(value) > 500 for value in stored.values()):  # noqa: PLR2004
        raise _Rejected(400, error_type, "Invalid metadata")
    return stored


def _metadata_text(value: object) -> str:
    return value if isinstance(value, str) else _json.dumps(value)


def _breakdown(transaction: _Transaction) -> dict[str, object]:
    breakdown: dict[str, object] = {"base": transaction.base}
    if transaction.fee:
        breakdown["fee"] = transaction.fee
    return breakdown


def _transaction_json(transaction: _Transaction, *, with_payable: bool) -> dict[str, object]:
    metadata: dict[str, object] = {"externalMetadata": dict(transaction.metadata)}
    if transaction.status == TRANSACTION_PAID and transaction.payment_method == "CODI":
        metadata = {**_FAKE_PAYER, "trackingKey": transaction.tracking_key, **metadata}
        if transaction.description is not None:
            metadata["description"] = transaction.description
    payload: dict[str, object] = {
        "id": transaction.id,
        "status": transaction.status,
        "amount": transaction.base + transaction.fee,
        "amountBreakdown": _breakdown(transaction),
        "currency": "MXN",
        "paymentMethod": transaction.payment_method,
        "dateCreated": _timestamp(transaction.date_created),
        "metadata": metadata,
    }
    if with_payable:
        payload["payableType"] = transaction.payable_type
        payload["payableId"] = transaction.payable_id
    if transaction.description is not None:
        payload["description"] = transaction.description
    if transaction.date_paid is not None:
        payload["datePaid"] = _timestamp(transaction.date_paid)
    return payload


def _plain(record: _Qr | _Link | _Transaction) -> dict[str, object]:
    """A record as JSON can hold it: times as ISO 8601 text, amounts as decimal text."""
    plain: dict[str, object] = {}
    for name, value in dataclasses.asdict(record).items():
        if isinstance(value, datetime):
            plain[name] = value.isoformat()
        elif isinstance(value, Decimal):
            plain[name] = str(value)
        else:
            plain[name] = value
    return plain


def _revived(fields: Mapping[str, Any]) -> dict[str, Any]:
    """The opposite of ``_plain``. The field names say which text was a time or an amount."""
    revived: dict[str, Any] = {}
    for name, value in fields.items():
        if value is not None and name in _STATE_TIMES:
            revived[name] = datetime.fromisoformat(value)
        elif name in _STATE_AMOUNTS:
            revived[name] = Decimal(value)
        else:
            revived[name] = value
    return revived


def _payment(transaction: _Transaction, *, client_reference_id: str | None = None) -> FakePayment:
    return FakePayment(
        transaction_id=transaction.id,
        api_key_id=transaction.account,
        payable_type=transaction.payable_type,
        payable_id=transaction.payable_id,
        amount=transaction.base + transaction.fee,
        date_paid=transaction.date_paid or transaction.date_created,
        concept=transaction.description,
        reference=transaction.reference,
        metadata=dict(transaction.metadata),
        payment_method=transaction.payment_method,
        tracking_key=transaction.tracking_key,
        client_reference_id=client_reference_id,
    )


def _page_token(start: int) -> str:
    return base64.urlsafe_b64encode(_json.dumps({"start": start}).encode()).decode()


def _page_start(token: str | None) -> int:
    if token is None:
        return 0
    try:
        start = _json.loads(base64.urlsafe_b64decode(token.encode()))["start"]
    except (ValueError, KeyError, TypeError, binascii.Error):
        start = None
    start = _integer(start)
    if start is None or start < 0:
        raise _Rejected(400, "INVALID_PARAMETERS", "Invalid nextToken")
    return start


def _timestamp(moment: datetime) -> int:
    return int(moment.timestamp())


def _digits(count: int) -> str:
    return "".join(secrets.choice("0123456789") for _ in range(count))


def _ulid(moment: datetime) -> str:
    """A ULID: 48 bits of milliseconds followed by 80 random bits, in Crockford base 32."""
    value = (int(moment.timestamp() * 1000) << 80) | secrets.randbits(80)
    return "".join(_CROCKFORD[(value >> shift) & 31] for shift in range(125, -1, -5))


def _json_response(status: int, payload: object) -> httpx.Response:
    return httpx.Response(
        status, content=_json.dumps(payload), headers={"Content-Type": "application/json"}
    )


def _error_response(
    status: int, error_type: str, message: str, *, headers: Mapping[str, str] | None = None
) -> httpx.Response:
    payload = {"error": {"message": message, "type": error_type, "requestId": str(uuid.uuid4())}}
    return httpx.Response(
        status,
        content=_json.dumps(payload),
        headers={"Content-Type": "application/json", **(headers or {})},
    )
