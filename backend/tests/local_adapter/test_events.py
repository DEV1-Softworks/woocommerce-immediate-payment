"""Event construction must match what API Gateway sends (payload format 2.0)."""

import base64
from datetime import UTC, datetime

from cobro_inmediato.deployment import Route
from local_adapter.events import HttpRequest, build_event, match_route

NOW = datetime(2026, 12, 3, 18, 30, 0, tzinfo=UTC)
CHARGE = Route(method="GET", path="/v1/charges/{charge_id}", function="charges", auth="none")
CREATE = Route(method="POST", path="/v1/charges", function="charges", auth="none")
ROUTES = (CREATE, CHARGE)


def _request(
    method: str = "GET",
    path: str = "/v1/charges/abc",
    query_string: str = "",
    headers: tuple[tuple[str, str], ...] = (),
    body: bytes = b"",
) -> HttpRequest:
    return HttpRequest(
        method=method,
        path=path,
        query_string=query_string,
        headers=headers,
        body=body,
        source_ip="203.0.113.7",
    )


def test_match_route_extracts_path_parameters() -> None:
    assert match_route(ROUTES, "GET", "/v1/charges/ch_123") == (CHARGE, {"charge_id": "ch_123"})
    assert match_route(ROUTES, "POST", "/v1/charges") == (CREATE, {})


def test_match_route_rejects_what_api_gateway_would() -> None:
    assert match_route(ROUTES, "DELETE", "/v1/charges/ch_123") is None
    assert match_route(ROUTES, "GET", "/v1/charges") is None
    assert match_route(ROUTES, "GET", "/v1/charges/") is None
    assert match_route(ROUTES, "GET", "/v1/charges/ch_123/extra") is None
    assert match_route(ROUTES, "POST", "/v1/charges/") is None


def test_event_carries_route_and_request_context() -> None:
    event = build_event(
        _request(headers=(("Host", "api.test"), ("User-Agent", "pytest"))),
        CHARGE,
        {"charge_id": "abc"},
        NOW,
    )

    assert event["version"] == "2.0"
    assert event["routeKey"] == "GET /v1/charges/{charge_id}"
    assert event["rawPath"] == "/v1/charges/abc"
    assert event["pathParameters"] == {"charge_id": "abc"}
    assert event["requestContext"]["http"] == {
        "method": "GET",
        "path": "/v1/charges/abc",
        "protocol": "HTTP/1.1",
        "sourceIp": "203.0.113.7",
        "userAgent": "pytest",
    }
    assert event["requestContext"]["domainName"] == "api.test"
    assert event["requestContext"]["timeEpoch"] == 1796322600000
    assert event["requestContext"]["time"] == "03/Dec/2026:18:30:00 +0000"
    assert "body" not in event
    assert "queryStringParameters" not in event
    assert "cookies" not in event


def test_headers_are_lowercased_and_repeats_joined() -> None:
    event = build_event(
        _request(headers=(("Webhook-Id", "msg_1"), ("X-Thing", "a"), ("x-thing", "b"))),
        CHARGE,
        {"charge_id": "abc"},
        NOW,
    )

    assert event["headers"] == {
        "webhook-id": "msg_1",
        "x-thing": "a,b",
        # Added by API Gateway itself, and so by the adapter.
        "x-forwarded-proto": "http",
        "x-forwarded-for": "203.0.113.7",
    }


def test_cookies_move_out_of_the_headers() -> None:
    event = build_event(
        _request(headers=(("Cookie", "a=1; b=2"),)), CHARGE, {"charge_id": "abc"}, NOW
    )

    assert event["cookies"] == ["a=1", "b=2"]
    assert "cookie" not in event["headers"]


def test_query_string_is_kept_raw_and_parsed() -> None:
    event = build_event(
        _request(query_string="a=1&b=x%20y&a=2&empty="), CHARGE, {"charge_id": "abc"}, NOW
    )

    assert event["rawQueryString"] == "a=1&b=x%20y&a=2&empty="
    assert event["queryStringParameters"] == {"a": "1,2", "b": "x y", "empty": ""}


def test_json_body_is_passed_as_text_byte_for_byte() -> None:
    body = '{"amount": 150.00,  "concept": "Café"}'.encode()
    event = build_event(
        _request(
            method="POST",
            path="/v1/charges",
            headers=(("Content-Type", "application/json; charset=utf-8"),),
            body=body,
        ),
        CREATE,
        {},
        NOW,
    )

    assert event["isBase64Encoded"] is False
    assert event["body"].encode("utf-8") == body


def test_other_bodies_are_base64_encoded() -> None:
    body = b"a=1&b=2"
    event = build_event(
        _request(
            method="POST",
            path="/v1/charges",
            headers=(("Content-Type", "application/x-www-form-urlencoded"),),
            body=body,
        ),
        CREATE,
        {},
        NOW,
    )

    assert event["isBase64Encoded"] is True
    assert base64.b64decode(event["body"]) == body
