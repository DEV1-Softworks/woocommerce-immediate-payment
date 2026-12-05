"""The HTTP server that invokes Lambda handlers for local requests."""

import base64
import importlib
import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar
from urllib.parse import urlsplit

from cobro_inmediato.deployment import AUTH_NONE, Deployment, Route
from local_adapter.events import HttpRequest, build_authorizer_event, build_event, match_route

logger = logging.getLogger("local_adapter")

# API Gateway HTTP APIs reject larger payloads before they reach a function.
MAX_BODY_BYTES = 10 * 1024 * 1024
LAMBDA_TIMEOUT_MS = 30_000

LambdaHandler = Callable[[dict[str, Any], Any], Any]
LocalRoute = Callable[[HttpRequest], "HttpResponse"]


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """What goes back on the wire."""

    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes


@dataclass(frozen=True, slots=True)
class LocalLambdaContext:
    """The parts of the Lambda context object that handlers and Powertools read."""

    function_name: str
    aws_request_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    function_version: str = "$LATEST"
    memory_limit_in_mb: int = 256
    log_group_name: str = "local"
    log_stream_name: str = "local"
    _deadline: float = field(default_factory=lambda: time.monotonic() + LAMBDA_TIMEOUT_MS / 1000)

    @property
    def invoked_function_arn(self) -> str:
        return f"arn:aws:lambda:local:000000000000:function:{self.function_name}"

    def get_remaining_time_in_millis(self) -> int:
        return max(0, int((self._deadline - time.monotonic()) * 1000))


def local_context(function_name: str, *, timeout_seconds: float) -> LocalLambdaContext:
    """A context for a function that is given more or less time than the default."""
    return LocalLambdaContext(
        function_name=function_name, _deadline=time.monotonic() + timeout_seconds
    )


def _message(status: HTTPStatus, text: str) -> HttpResponse:
    """An error body in the shape API Gateway itself uses."""
    return HttpResponse(
        status=status,
        headers=(("Content-Type", "application/json"),),
        body=json.dumps({"message": text}).encode("utf-8"),
    )


def _to_response(result: Any) -> HttpResponse:
    """Translate a Lambda result (payload format 2.0) into an HTTP response."""
    if not isinstance(result, dict) or "statusCode" not in result:
        # Without a statusCode, API Gateway answers 200 with the result as a JSON body.
        text = result if isinstance(result, str) else json.dumps(result)
        return HttpResponse(
            status=HTTPStatus.OK,
            headers=(("Content-Type", "application/json"),),
            body=text.encode("utf-8"),
        )

    raw_body = str(result.get("body") or "")
    body = base64.b64decode(raw_body) if result.get("isBase64Encoded") else raw_body.encode("utf-8")
    headers = [(str(name), str(value)) for name, value in (result.get("headers") or {}).items()]
    headers.extend(("Set-Cookie", str(cookie)) for cookie in result.get("cookies") or [])
    return HttpResponse(status=int(result["statusCode"]), headers=tuple(headers), body=body)


class LocalApi:
    """Routes requests to Lambda handlers the way the deployed HTTP API does."""

    def __init__(self, deployment: Deployment) -> None:
        self._deployment = deployment
        self._handlers: dict[str, LambdaHandler] = {}
        self._local_routes: dict[tuple[str, str], LocalRoute] = {}

    def add_local_route(self, method: str, path: str, route: LocalRoute) -> None:
        """Answer a path from this process alone: no function behind it and no place in AWS.

        For what only a development machine has, like the pretend Pey. Keep such paths
        outside ``/v1``, where the deployed API lives.
        """
        self._local_routes[(method, path)] = route

    def handler_for(self, function: str) -> LambdaHandler:
        """The ``handler`` of a function of the deployment, imported on first use."""
        if function not in self._handlers:
            module = importlib.import_module(self._deployment.functions[function])
            self._handlers[function] = module.handler
        return self._handlers[function]

    def handle(self, request: HttpRequest) -> HttpResponse:
        local = self._local_routes.get((request.method, request.path))
        if local is not None:
            try:
                return local(request)
            except Exception:
                logger.exception("Local route %s %s raised", request.method, request.path)
                return _message(HTTPStatus.INTERNAL_SERVER_ERROR, "Internal Server Error")
        match = match_route(self._deployment.routes, request.method, request.path)
        if match is None:
            return _message(HTTPStatus.NOT_FOUND, "Not Found")
        route, path_parameters = match

        event = build_event(request, route, path_parameters, datetime.now(UTC))
        if route.auth != AUTH_NONE:
            refusal = self._authorize(route, event)
            if refusal is not None:
                return refusal
        context = LocalLambdaContext(function_name=route.function)
        try:
            result = self.handler_for(route.function)(event, context)
        except Exception:
            # A crashed function reaches the caller as a bare 500, exactly as in AWS.
            logger.exception("Function %s raised", route.function)
            return _message(HTTPStatus.INTERNAL_SERVER_ERROR, "Internal Server Error")
        return _to_response(result)

    def _authorize(self, route: Route, event: dict[str, Any]) -> HttpResponse | None:
        """Run the route's Lambda authorizer as API Gateway would. ``None`` lets the request in.

        On success the authorizer's context is added to the event, where the function
        finds it under ``requestContext.authorizer.lambda``.
        """
        authorizer = self._deployment.authorizers[route.auth]
        if not all(event["headers"].get(name) for name in authorizer.identity_headers):
            # API Gateway does not even call the authorizer without its identity sources.
            return _message(HTTPStatus.UNAUTHORIZED, "Unauthorized")
        try:
            decision = self.handler_for(authorizer.function)(
                build_authorizer_event(event, authorizer.identity_headers),
                LocalLambdaContext(function_name=authorizer.function),
            )
        except Exception:
            logger.exception("Authorizer %s raised", authorizer.function)
            return _message(HTTPStatus.INTERNAL_SERVER_ERROR, "Internal Server Error")
        if not isinstance(decision, dict) or decision.get("isAuthorized") is not True:
            return _message(HTTPStatus.FORBIDDEN, "Forbidden")
        event["requestContext"]["authorizer"] = {"lambda": dict(decision.get("context") or {})}
        return None


class _RequestHandler(BaseHTTPRequestHandler):
    api: ClassVar[LocalApi]
    protocol_version = "HTTP/1.1"

    def _dispatch(self) -> None:
        started = time.monotonic()
        url = urlsplit(self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1

        if length < 0:
            response = _message(HTTPStatus.BAD_REQUEST, "Bad Request")
            self.close_connection = True
        elif length > MAX_BODY_BYTES:
            response = _message(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request Entity Too Large")
            self.close_connection = True
        else:
            response = self.api.handle(
                HttpRequest(
                    method=self.command,
                    path=url.path,
                    query_string=url.query,
                    headers=tuple(self.headers.items()),
                    body=self.rfile.read(length) if length else b"",
                    source_ip=self.client_address[0],
                )
            )

        self.send_response(response.status)
        for name, value in response.headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(response.body)))
        self.end_headers()
        self.wfile.write(response.body)
        # The query string is left out on purpose: it can carry tokens.
        logger.info(
            "%s %s -> %d (%d ms)",
            self.command,
            url.path,
            response.status,
            (time.monotonic() - started) * 1000,
        )

    do_GET = _dispatch  # noqa: N815 -- names required by BaseHTTPRequestHandler
    do_POST = _dispatch  # noqa: N815
    do_PUT = _dispatch  # noqa: N815
    do_PATCH = _dispatch  # noqa: N815
    do_DELETE = _dispatch  # noqa: N815

    def log_message(self, format: str, *args: Any) -> None:
        """Silence the default per-request line; ``_dispatch`` logs its own."""


def make_server(host: str, port: int, api: LocalApi) -> ThreadingHTTPServer:
    """Create the server. Port 0 picks a free port, which the tests rely on."""
    handler = type("BoundRequestHandler", (_RequestHandler,), {"api": api})
    return ThreadingHTTPServer((host, port), handler)
