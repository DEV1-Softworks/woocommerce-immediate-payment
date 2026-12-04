"""Errors raised by the Pey client.

None of them carries the API key, a request body or a response body, and their text is safe
to log. After a failed POST the caller must know whether Pey may have created the resource
anyway, because a POST is never retried:

- ``PeyValidationError`` and ``PeyTransportError`` with ``request_sent=False``: nothing was
  sent, so nothing was created.
- ``PeyAuthError``, ``PeyForbiddenError``, ``PeyNotFoundError``, ``PeyRequestError`` and
  ``PeyRateLimitError``: Pey refused the request.
- ``PeyServerError``, ``PeyProtocolError`` and ``PeyTransportError`` with
  ``request_sent=True``: the outcome is unknown.
"""


class PeyError(Exception):
    """Base class for every error of the Pey client."""


class PeyConfigurationError(PeyError):
    """The client cannot be built: bad ``PEY_MODE``, or an API key that is not usable."""


class PeyValidationError(PeyError, ValueError):
    """An argument breaks a documented Pey limit. Raised before anything is sent."""


class PeyTransportError(PeyError):
    """No HTTP response arrived: connection failure, timeout or a broken exchange.

    ``request_sent`` is False when the connection was never established, which guarantees
    that Pey did not process the request. ``kind`` names the underlying failure.
    """

    def __init__(self, operation: str, *, kind: str, request_sent: bool) -> None:
        self.operation = operation
        self.kind = kind
        self.request_sent = request_sent
        sent = "after the request was sent" if request_sent else "before the request was sent"
        super().__init__(f"{operation} failed {sent} ({kind})")


class PeyProtocolError(PeyError):
    """Pey answered with something the client cannot interpret.

    The text names the operation and the offending field, never a value from the response.
    """

    def __init__(self, operation: str, problem: str) -> None:
        self.operation = operation
        super().__init__(f"{operation}: {problem}")


class PeyApiError(PeyError):
    """Pey answered with an error status.

    ``error_type`` and ``request_id`` come from Pey's error envelope and are safe to log.
    Pey's free-text message is discarded on purpose: it can echo request data (a phone
    number, say), and ``error_type`` is enough to choose what to tell the merchant.
    """

    def __init__(
        self,
        operation: str,
        *,
        status_code: int,
        error_type: str | None = None,
        request_id: str | None = None,
    ) -> None:
        self.operation = operation
        self.status_code = status_code
        self.error_type = error_type
        self.request_id = request_id
        super().__init__(
            f"{operation} returned {status_code}"
            f" (type={error_type or 'unknown'}, requestId={request_id or 'unknown'})"
        )


class PeyAuthError(PeyApiError):
    """Pey rejected the API key: the store has to connect again with a valid one."""


class PeyForbiddenError(PeyApiError):
    """The API key is valid but may not access this resource."""


class PeyNotFoundError(PeyApiError):
    """The resource does not exist, or it belongs to another API key."""


class PeyRequestError(PeyApiError):
    """Pey refused the request as invalid (any other 4xx)."""


class PeyRateLimitError(PeyApiError):
    """Pey's call limit was reached. ``retry_after`` is in seconds, when Pey sent one."""

    def __init__(
        self,
        operation: str,
        *,
        status_code: int,
        error_type: str | None = None,
        request_id: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(
            operation, status_code=status_code, error_type=error_type, request_id=request_id
        )
        self.retry_after = retry_after


class PeyServerError(PeyApiError):
    """Pey failed (5xx). After a POST, the resource may or may not exist."""
