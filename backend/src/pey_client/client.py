"""HTTP client for the Pey API (https://docs.pey.mx).

One instance holds one store's API key and is meant to live for a single backend call:
build it, make the request, close it.

Rules this module enforces:

- A POST is sent once. Pey has no idempotency keys, so a second POST could create a second
  charge. Nothing here retries one: not the client, not the transport, not a reused
  connection that turned out to be stale.
- A GET is retried on connection failures, 429 and 5xx, with backoff, honouring
  ``Retry-After``, inside one time budget for the whole call.
- The API key, request bodies and response bodies never reach a log line, an exception or a
  ``repr``.
"""

import logging
import random
import re
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Any, ClassVar, Self
from urllib.parse import quote

import httpx

from pey_client import _json, _parsing, _validation, metrics
from pey_client.errors import (
    PeyApiError,
    PeyAuthError,
    PeyForbiddenError,
    PeyNotFoundError,
    PeyProtocolError,
    PeyRateLimitError,
    PeyRequestError,
    PeyServerError,
    PeyTransportError,
)
from pey_client.models import (
    CodiQr,
    PaymentLink,
    PaymentLinkDetails,
    PushNotification,
    Transaction,
    TransactionPage,
)

API_BASE_URL = "https://api.pey.mx"
USER_AGENT = "cobro-inmediato-backend"

CONNECT_TIMEOUT_SECONDS = 5.0
# Budget for one client call, retries and the waits between them included.
TOTAL_TIMEOUT_SECONDS = 15.0
GET_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 0.3
BACKOFF_CAP_SECONDS = 2.0
# A retry is pointless with less time than this left in the budget.
MIN_ATTEMPT_SECONDS = 1.0

_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
# Failures that happen before a single byte of the request is written.
_NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
# Pey's error type and request id are logged, so they are held to a safe alphabet.
_LOGGABLE_TOKEN = re.compile(r"[A-Za-z0-9_.:-]{1,128}")

logger = logging.getLogger("pey_client")


class PeyClient:
    """Typed access to the Pey endpoints the backend uses.

    Amounts are ``Decimal`` pesos with at most two decimals. ``transport``, ``sleep`` and
    ``clock`` exist for tests and for ``FakePeyClient``.
    """

    mode: ClassVar[str] = "live"

    def __init__(
        self,
        api_key: str,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sleep = sleep
        self._clock = clock
        self._http = httpx.Client(
            base_url=API_BASE_URL,
            headers={
                "Authorization": f"Bearer {_validation.api_key(api_key)}",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
            # retries=0: the transport must never repeat a request on its own.
            # No keep-alive: a POST written to a connection the server already closed fails
            # with its outcome unknown, and it cannot be retried.
            transport=transport
            or httpx.HTTPTransport(retries=0, limits=httpx.Limits(max_keepalive_connections=0)),
            # A redirect would carry the API key to another URL.
            follow_redirects=False,
            # Ignore proxy and netrc settings from the environment.
            trust_env=False,
        )

    def __repr__(self) -> str:
        return f"{type(self).__name__}(mode={self.mode!r})"

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    # --- Charges -------------------------------------------------------------

    def create_qr(
        self,
        *,
        amount: Decimal,
        concept: str,
        expiration_seconds: int,
        reference: str = "0",
        metadata: Mapping[str, str] | None = None,
    ) -> CodiQr:
        """Create a CoDi QR for a fixed amount.

        Pey lets a QR be paid more than once until it expires, and offers no way to cancel
        it, so the expiration is mandatory here and can never be "none".
        """
        body: dict[str, object] = {
            "amount": _validation.amount(amount),
            "concept": _validation.concept(concept),
            "expiration": _validation.expiration(expiration_seconds),
            "numRef": _validation.reference(reference),
        }
        if metadata:
            body["metadata"] = _validation.metadata(metadata)
        operation = "POST /codi/qr"
        return _parsing.codi_qr(operation, self._request("POST", "/codi/qr", body=body))

    def create_push(
        self,
        *,
        amount: Decimal,
        phone_number: str,
        concept: str,
        expiration_seconds: int,
        reference: str = "0",
        metadata: Mapping[str, str] | None = None,
    ) -> PushNotification:
        """Send a CoDi payment request to the payer's banking app."""
        body: dict[str, object] = {
            "amount": _validation.amount(amount, maximum=_validation.MAX_PUSH_AMOUNT),
            "phoneNumber": _validation.phone_number(phone_number),
            "concept": _validation.concept(concept),
            "expiration": _validation.expiration(expiration_seconds),
            "numRef": _validation.reference(reference),
        }
        if metadata:
            body["metadata"] = _validation.metadata(metadata)
        operation = "POST /codi/pn"
        return _parsing.push_notification(operation, self._request("POST", "/codi/pn", body=body))

    def create_payment_link(
        self,
        *,
        amount: Decimal,
        success_url: str,
        back_url: str,
        client_reference_id: str | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> PaymentLink:
        """Create a hosted payment page for the exact amount: no tip, one payment.

        A payment link never expires and cannot be cancelled.
        """
        body: dict[str, object] = {
            "amount": _validation.amount(amount),
            "successUrl": _validation.https_url("success_url", success_url),
            "backUrl": _validation.https_url("back_url", back_url),
            "hasTip": False,
            "isMultiplePayments": False,
        }
        if client_reference_id is not None:
            body["clientReferenceId"] = _validation.client_reference_id(client_reference_id)
        if metadata:
            body["metadata"] = _validation.metadata(metadata)
        operation = "POST /payment-link/create"
        return _parsing.payment_link(
            operation, self._request("POST", "/payment-link/create", body=body)
        )

    # --- Lookups -------------------------------------------------------------

    def get_transaction(self, transaction_id: str) -> Transaction:
        """Fetch a transaction. Raises ``PeyNotFoundError`` if it belongs to another key."""
        ids = {"id": _validation.resource_id("transaction_id", transaction_id)}
        operation = "GET /transaction/{id}"
        return _parsing.transaction(operation, self._request("GET", "/transaction/{id}", ids=ids))

    def list_qr_transactions(self, qr_id: str, *, next_token: str | None = None) -> TransactionPage:
        """List the payments a QR has received, one page at a time."""
        ids = {"id": _validation.resource_id("qr_id", qr_id)}
        operation = "GET /transaction/codi/qr/{id}"
        return _parsing.transaction_page(
            operation,
            self._request("GET", "/transaction/codi/qr/{id}", ids=ids, params=_page(next_token)),
        )

    def get_payment_link(self, link_id: str) -> PaymentLinkDetails:
        """Fetch a payment link together with the payments made through it."""
        ids = {"id": _validation.resource_id("link_id", link_id)}
        operation = "GET /payment-link/{id}"
        return _parsing.payment_link_details(
            operation, self._request("GET", "/payment-link/{id}", ids=ids)
        )

    def validate_api_key(self) -> None:
        """Check that Pey accepts the API key. Raises ``PeyAuthError`` when it does not.

        Pey has no endpoint that describes a key, so this lists the key's transactions and
        throws the answer away unread: it holds payers' CLABEs.
        """
        self._request("GET", "/transaction/api-key")

    # --- Transport -----------------------------------------------------------

    def _request(
        self,
        method: str,
        template: str,
        *,
        ids: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        body: Mapping[str, object] | None = None,
    ) -> Any:
        operation = f"{method} {template}"
        path = template.format(
            **{name: quote(value, safe="") for name, value in (ids or {}).items()}
        )
        content = None if body is None else _json.dumps(body).encode()
        headers = {} if content is None else {"Content-Type": "application/json"}
        # Only a GET may be sent again.
        attempts = GET_ATTEMPTS if method == "GET" else 1
        deadline = self._clock() + TOTAL_TIMEOUT_SECONDS

        attempt = 0
        while True:
            attempt += 1
            remaining = max(deadline - self._clock(), MIN_ATTEMPT_SECONDS)
            request = self._http.build_request(
                method,
                path,
                params=params,
                content=content,
                headers=headers,
                timeout=httpx.Timeout(remaining, connect=min(CONNECT_TIMEOUT_SECONDS, remaining)),
            )
            outcome = self._attempt(operation, request, attempt)
            if isinstance(outcome, _Success):
                return outcome.payload

            # Raised here, outside any ``except`` block, so that nothing from httpx is
            # attached to the error as its cause or context.
            wait = self._retry_wait(outcome, attempt)
            if attempt >= attempts or wait is None:
                raise outcome
            if wait > deadline - self._clock() - MIN_ATTEMPT_SECONDS:
                raise outcome
            logger.warning(
                "Pey %s will be retried (attempt %d of %d)",
                operation,
                attempt,
                attempts,
                extra={"pey_operation": operation, "pey_attempt": attempt},
            )
            self._sleep(wait)

    def _attempt(
        self, operation: str, request: httpx.Request, attempt: int
    ) -> "_Success | PeyApiError | PeyTransportError | PeyProtocolError":
        """Send once and describe what happened. Failures are returned, not raised."""
        started = self._clock()
        response = self._send(operation, request)
        elapsed_ms = round((self._clock() - started) * 1000)
        # Counted here, where every request to Pey passes exactly once per attempt.
        metrics.record_attempt(
            failed=isinstance(response, PeyTransportError)
            or httpx.codes.is_server_error(response.status_code)
        )

        if isinstance(response, PeyTransportError):
            logger.warning(
                "Pey %s got no response (%s)",
                operation,
                response.kind,
                extra={
                    "pey_operation": operation,
                    "pey_attempt": attempt,
                    "pey_duration_ms": elapsed_ms,
                    "pey_failure": response.kind,
                },
            )
            return response

        status = response.status_code
        if httpx.codes.is_success(status):
            logger.debug(
                "Pey %s -> %d",
                operation,
                status,
                extra={
                    "pey_operation": operation,
                    "pey_attempt": attempt,
                    "pey_duration_ms": elapsed_ms,
                    "pey_status": status,
                },
            )
            try:
                return _Success(_json.loads(response.content))
            except ValueError:
                return PeyProtocolError(operation, "the response is not valid JSON")

        error = _api_error(operation, response)
        error_type = error.error_type if isinstance(error, PeyApiError) else None
        request_id = error.request_id if isinstance(error, PeyApiError) else None
        logger.warning(
            "Pey %s -> %d (type=%s, requestId=%s)",
            operation,
            status,
            error_type,
            request_id,
            extra={
                "pey_operation": operation,
                "pey_attempt": attempt,
                "pey_duration_ms": elapsed_ms,
                "pey_status": status,
                "pey_error_type": error_type,
                "pey_request_id": request_id,
            },
        )
        return error

    def _send(self, operation: str, request: httpx.Request) -> httpx.Response | PeyTransportError:
        """An httpx exception references the request, and with it the Authorization header,
        so only its class name survives."""
        try:
            return self._http.send(request)
        except httpx.RequestError as exc:
            return PeyTransportError(
                operation,
                kind=type(exc).__name__,
                request_sent=not isinstance(exc, _NEVER_SENT),
            )

    def _retry_wait(self, error: Exception, attempt: int) -> float | None:
        """Seconds to wait before trying again, or ``None`` if the error is final."""
        if isinstance(error, PeyRateLimitError) and error.retry_after is not None:
            # TODO(pey-docs): whether Pey sends Retry-After is undocumented (known gap 3).
            return error.retry_after
        retryable = isinstance(error, PeyTransportError) or (
            isinstance(error, PeyApiError) and error.status_code in _RETRYABLE_STATUS
        )
        if not retryable:
            return None
        ceiling: float = min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (attempt - 1))
        # Jitter spreads out stores that hit the same Pey hiccup; it guards nothing secret.
        return ceiling * random.uniform(0.5, 1.0)  # noqa: S311


class _Success:
    __slots__ = ("payload",)

    def __init__(self, payload: Any) -> None:
        self.payload = payload


def _page(next_token: str | None) -> dict[str, str] | None:
    return None if next_token is None else {"nextToken": next_token}


def _api_error(operation: str, response: httpx.Response) -> PeyApiError | PeyProtocolError:
    status = response.status_code
    error_type, request_id = _error_envelope(response)

    if status == httpx.codes.TOO_MANY_REQUESTS:
        return PeyRateLimitError(
            operation,
            status_code=status,
            error_type=error_type,
            request_id=request_id,
            retry_after=_retry_after(response),
        )

    kind: type[PeyApiError]
    if status == httpx.codes.UNAUTHORIZED or error_type == "AUTH_ERROR":
        kind = PeyAuthError
    elif status == httpx.codes.FORBIDDEN:
        # TODO(pey-docs): the response for a bad API key is undocumented (known gap 1).
        # Pey documents 403 FORBIDDEN, in its own error envelope, for a resource of another
        # account. A 403 without that envelope comes from the gateway in front of Pey, and
        # is read as a rejected key.
        kind = PeyForbiddenError if error_type else PeyAuthError
    elif status == httpx.codes.NOT_FOUND:
        kind = PeyNotFoundError
    elif httpx.codes.is_client_error(status):
        kind = PeyRequestError
    elif httpx.codes.is_server_error(status):
        kind = PeyServerError
    else:
        # 1xx and 3xx: redirects are not followed, so this is not an answer from the API.
        return PeyProtocolError(operation, f"unexpected status {status}")
    return kind(operation, status_code=status, error_type=error_type, request_id=request_id)


def _error_envelope(response: httpx.Response) -> tuple[str | None, str | None]:
    """Read ``type`` and ``requestId`` from ``{"error": {...}}``, trusting neither.

    The ``message`` next to them is left behind: see ``PeyApiError``.
    """
    try:
        payload = _json.loads(response.content)
    except ValueError:
        return None, None
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return None, None
    return _loggable(error.get("type")), _loggable(error.get("requestId"))


def _loggable(value: object) -> str | None:
    return value if isinstance(value, str) and _LOGGABLE_TOKEN.fullmatch(value) else None


def _retry_after(response: httpx.Response) -> float | None:
    """``Retry-After`` in seconds; it may be a number of seconds or an HTTP date."""
    raw = response.headers.get("retry-after", "").strip()
    if not raw:
        return None
    if raw.isascii() and raw.isdigit():
        return float(raw)
    try:
        when = parsedate_to_datetime(raw)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())
