"""What the HTTP handlers share: error responses, body parsing and a last line of defence."""

import json
import traceback
from collections.abc import Callable, Collection
from http import HTTPStatus
from pathlib import Path
from typing import Any

from aws_lambda_powertools.event_handler import Response

from cobro_inmediato.store_auth import BodyMismatchError, signed_body

JSON = "application/json"
# Responses can carry secrets (connect, rotate): no cache may keep them.
NO_STORE = {"Cache-Control": "no-store"}


class ApiError(Exception):
    """A request the backend refuses. ``code`` is for programs, ``message`` for people.

    Neither may quote the request: bodies carry credentials.
    """

    def __init__(
        self,
        status: HTTPStatus,
        code: str,
        message: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers or {}
        super().__init__(f"{status.value} {code}")


class UnhandledError(Exception):
    """Stands in for an exception nobody handled. Holds its class name and nothing else."""


def json_response(status: HTTPStatus, body: dict[str, Any], **headers: str) -> Response[str]:
    return Response(
        status_code=status.value,
        content_type=JSON,
        body=json.dumps(body, separators=(",", ":")),
        headers={**NO_STORE, **headers},
    )


def error_response(error: ApiError) -> Response[str]:
    return json_response(
        error.status, {"error": {"code": error.code, "message": error.message}}, **error.headers
    )


def json_object(
    body: bytes,
    *,
    max_bytes: int,
    required: Collection[str] = (),
    optional: Collection[str] = (),
) -> dict[str, Any]:
    """Decode a JSON object with exactly the expected fields, or raise a 400.

    The errors are raised outside the ``except`` block: a ``JSONDecodeError`` keeps the whole
    document, and chaining it would carry the body along.
    """
    problem: str | None = None
    decoded: Any = None
    if len(body) > max_bytes:
        raise ApiError(
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body_too_large", "The body is too large."
        )
    try:
        decoded = json.loads(body)
    except ValueError:
        problem = "The body is not valid JSON."
    if problem is None and not isinstance(decoded, dict):
        problem = "The body must be a JSON object."
    if problem is None:
        missing = sorted(set(required) - set(decoded))
        unknown = sorted(set(decoded) - set(required) - set(optional))
        if missing:
            problem = f"Missing fields: {', '.join(missing)}."
        elif unknown:
            # Field names only, and only a few: they come from the caller.
            problem = f"Unknown fields: {', '.join(name[:40] for name in unknown[:5])}."
    if problem is not None:
        raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_request", problem)
    result: dict[str, Any] = decoded
    return result


def signed_request(event: dict[str, Any]) -> tuple[str, bytes]:
    """The store that signed this request and its body, once the body is known to be signed.

    For the first line of every route behind the store authorizer, before anything is
    parsed. The authorizer vouched for a hash; this compares the body with it.
    """
    signer: str | None = None
    body = b""
    try:
        signer, body = signed_body(event)
    except BodyMismatchError:
        signer = None
    if signer is None:
        raise ApiError(
            HTTPStatus.UNAUTHORIZED, "body_not_signed", "The body does not match its signature."
        )
    return signer, body


def guarded(
    resolve: Callable[[], dict[str, Any]], *, safe: tuple[type[Exception], ...] = ()
) -> dict[str, Any]:
    """Run a handler and replace any exception it lets through with a bare ``UnhandledError``.

    The function still fails, so the error alarm fires, but what the Lambda runtime prints
    is the class name of the original exception and the line that raised it: not its
    traceback and not the exceptions chained to it, any of which could hold a request body.
    Its message is kept only for the classes listed in ``safe``, whose text is known to
    carry no request data. The replacement is raised after the ``except`` block, so the
    original is not chained to it.
    """
    try:
        return resolve()
    except Exception as error:
        failure = UnhandledError(describe(error, safe=safe))
    raise failure


def describe(error: Exception, *, safe: tuple[type[Exception], ...] = ()) -> str:
    """An exception as its class and the line that raised it, fit for a log.

    Its message is added only for the classes in ``safe``.
    """
    where = traceback.extract_tb(error.__traceback__)[-1]
    summary = f"{type(error).__name__} at {Path(where.filename).name}:{where.lineno}"
    return f"{summary}: {error}" if isinstance(error, safe) else summary
