"""Builds API Gateway HTTP API events (payload format 2.0) from plain HTTP requests."""

import base64
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl

from cobro_inmediato.deployment import Route

# Content types API Gateway hands to Lambda as text. Any other body arrives base64-encoded,
# so handlers that verify a signature over the raw body must decode it first.
_TEXT_CONTENT_TYPES = frozenset({"application/json", "application/javascript", "application/xml"})


@dataclass(frozen=True, slots=True)
class HttpRequest:
    """An incoming HTTP request, as read off the socket."""

    method: str
    path: str
    query_string: str
    headers: tuple[tuple[str, str], ...]
    body: bytes
    source_ip: str


def match_route(
    routes: tuple[Route, ...], method: str, path: str
) -> tuple[Route, dict[str, str]] | None:
    """Find the route for a request and extract its ``{name}`` path parameters."""
    segments = path.split("/")
    for route in routes:
        pattern = route.path.split("/")
        if route.method != method or len(pattern) != len(segments):
            continue
        parameters: dict[str, str] = {}
        for expected, actual in zip(pattern, segments, strict=True):
            if expected.startswith("{") and expected.endswith("}") and actual:
                parameters[expected[1:-1]] = actual
            elif expected != actual:
                break
        else:
            return route, parameters
    return None


def _is_text(content_type: str) -> bool:
    media_type = content_type.split(";", 1)[0].strip().lower()
    return media_type.startswith("text/") or media_type in _TEXT_CONTENT_TYPES


def build_event(
    request: HttpRequest, route: Route, path_parameters: dict[str, str], now: datetime
) -> dict[str, Any]:
    """Return the event API Gateway would send to the route's Lambda function."""
    # API Gateway lower-cases header names and joins repeated headers with commas.
    headers: dict[str, str] = {}
    for name, value in request.headers:
        key = name.lower()
        headers[key] = f"{headers[key]},{value}" if key in headers else value
    cookie_header = headers.pop("cookie", None)

    event: dict[str, Any] = {
        "version": "2.0",
        "routeKey": route.route_key,
        "rawPath": request.path,
        "rawQueryString": request.query_string,
        "headers": headers,
        "requestContext": {
            "accountId": "000000000000",
            "apiId": "local",
            "domainName": headers.get("host", "localhost"),
            "domainPrefix": "local",
            "http": {
                "method": request.method,
                "path": request.path,
                "protocol": "HTTP/1.1",
                "sourceIp": request.source_ip,
                "userAgent": headers.get("user-agent", ""),
            },
            "requestId": str(uuid.uuid4()),
            "routeKey": route.route_key,
            "stage": "$default",
            "time": now.strftime("%d/%b/%Y:%H:%M:%S %z"),
            "timeEpoch": int(now.timestamp() * 1000),
        },
        "isBase64Encoded": False,
    }

    # API Gateway tells the function how the client reached it.
    headers.setdefault("x-forwarded-proto", "http")
    headers.setdefault("x-forwarded-for", request.source_ip)

    if cookie_header is not None:
        event["cookies"] = [cookie.strip() for cookie in cookie_header.split(";")]
    if request.query_string:
        query: dict[str, str] = {}
        for name, value in parse_qsl(request.query_string, keep_blank_values=True):
            query[name] = f"{query[name]},{value}" if name in query else value
        event["queryStringParameters"] = query
    if path_parameters:
        event["pathParameters"] = path_parameters
    if request.body:
        if _is_text(headers.get("content-type", "")):
            event["body"] = request.body.decode("utf-8")
        else:
            event["body"] = base64.b64encode(request.body).decode("ascii")
            event["isBase64Encoded"] = True
    return event


def build_authorizer_event(
    event: dict[str, Any], identity_headers: tuple[str, ...]
) -> dict[str, Any]:
    """Return what API Gateway sends to a Lambda authorizer (payload format 2.0) for a request.

    It is the request's event without the body: an authorizer never sees it.
    """
    authorizer_event = {
        name: value for name, value in event.items() if name not in ("body", "isBase64Encoded")
    }
    authorizer_event["type"] = "REQUEST"
    route = str(event["routeKey"]).replace(" ", "")
    authorizer_event["routeArn"] = f"arn:aws:execute-api:local:000000000000:local/$default/{route}"
    authorizer_event["identitySource"] = [event["headers"][name] for name in identity_headers]
    return authorizer_event
