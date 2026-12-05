"""The adapter must behave like API Gateway in front of the real handlers."""

import http.client
import json
import threading
import types
from collections.abc import Iterator
from typing import Any

import pytest

from cobro_inmediato.deployment import Deployment, load_deployment, parse_deployment
from local_adapter.events import HttpRequest
from local_adapter.server import MAX_BODY_BYTES, HttpResponse, LocalApi, make_server


def _echo(event: dict[str, Any], context: Any) -> dict[str, Any]:
    return {
        "statusCode": 201,
        "headers": {"Content-Type": "application/json", "X-Function": context.function_name},
        "body": json.dumps(event),
    }


def _bare(event: dict[str, Any], context: Any) -> dict[str, Any]:
    return {"hello": "world"}


def _crash(event: dict[str, Any], context: Any) -> dict[str, Any]:
    raise RuntimeError("secret detail that must not reach the caller")


@pytest.fixture
def fake_deployment(monkeypatch: pytest.MonkeyPatch) -> Deployment:
    """A deployment whose functions are small fakes registered as importable modules."""
    functions = {"echo": _echo, "bare": _bare, "crash": _crash}
    for name, handler in functions.items():
        module = types.ModuleType(f"fake_functions_{name}")
        module.handler = handler  # type: ignore[attr-defined]
        monkeypatch.setitem(__import__("sys").modules, module.__name__, module)
    return parse_deployment(
        {
            "table": {
                "partition_key": "pk",
                "sort_key": "sk",
                "ttl_attribute": "ttl",
                "indexes": [],
            },
            "credential_purposes": ["pey_api_key"],
            "functions": {name: {"module": f"fake_functions_{name}"} for name in functions},
            "routes": [
                {"method": "POST", "path": "/v1/echo/{item}", "function": "echo", "auth": "none"},
                {"method": "GET", "path": "/v1/bare", "function": "bare", "auth": "none"},
                {"method": "GET", "path": "/v1/crash", "function": "crash", "auth": "none"},
            ],
        }
    )


def _serve(deployment: Deployment) -> Iterator[http.client.HTTPConnection]:
    server = make_server("127.0.0.1", 0, LocalApi(deployment))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
    try:
        yield connection
    finally:
        connection.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


@pytest.fixture
def real_api() -> Iterator[http.client.HTTPConnection]:
    yield from _serve(load_deployment())


@pytest.fixture
def fake_api(fake_deployment: Deployment) -> Iterator[http.client.HTTPConnection]:
    yield from _serve(fake_deployment)


def _json(response: http.client.HTTPResponse) -> Any:
    return json.loads(response.read())


def test_health_route_runs_the_real_handler(real_api: http.client.HTTPConnection) -> None:
    real_api.request("GET", "/v1/health")
    response = real_api.getresponse()

    assert response.status == 200
    assert response.getheader("Content-Type") == "application/json"
    assert _json(response) == {"status": "ok"}


def test_unknown_route_is_404_like_api_gateway(real_api: http.client.HTTPConnection) -> None:
    real_api.request("GET", "/v1/nope")
    response = real_api.getresponse()

    assert response.status == 404
    assert _json(response) == {"message": "Not Found"}


def test_wrong_method_is_404(real_api: http.client.HTTPConnection) -> None:
    real_api.request("POST", "/v1/health", body=b"{}")
    response = real_api.getresponse()

    assert response.status == 404
    assert _json(response) == {"message": "Not Found"}


def test_request_reaches_the_handler_as_an_event(fake_api: http.client.HTTPConnection) -> None:
    body = b'{"amount": 1.00}'
    fake_api.request(
        "POST",
        "/v1/echo/abc?attempt=2",
        body=body,
        headers={"Content-Type": "application/json", "Webhook-Id": "msg_1"},
    )
    response = fake_api.getresponse()
    event = _json(response)

    assert response.status == 201
    assert response.getheader("X-Function") == "echo"
    assert event["routeKey"] == "POST /v1/echo/{item}"
    assert event["pathParameters"] == {"item": "abc"}
    assert event["queryStringParameters"] == {"attempt": "2"}
    assert event["headers"]["webhook-id"] == "msg_1"
    assert event["body"].encode("utf-8") == body


def test_result_without_status_code_becomes_a_json_200(
    fake_api: http.client.HTTPConnection,
) -> None:
    fake_api.request("GET", "/v1/bare")
    response = fake_api.getresponse()

    assert response.status == 200
    assert _json(response) == {"hello": "world"}


def test_crashing_function_is_a_bare_500(fake_api: http.client.HTTPConnection) -> None:
    fake_api.request("GET", "/v1/crash")
    response = fake_api.getresponse()
    text = response.read().decode("utf-8")

    assert response.status == 500
    assert json.loads(text) == {"message": "Internal Server Error"}
    assert "secret detail" not in text


def test_connection_is_reused_across_requests(fake_api: http.client.HTTPConnection) -> None:
    for _ in range(3):
        fake_api.request("GET", "/v1/bare")
        response = fake_api.getresponse()
        response.read()

        assert response.status == 200


def test_oversized_body_is_rejected_before_it_is_read(
    fake_api: http.client.HTTPConnection,
) -> None:
    fake_api.putrequest("POST", "/v1/echo/abc")
    fake_api.putheader("Content-Type", "application/json")
    fake_api.putheader("Content-Length", str(MAX_BODY_BYTES + 1))
    fake_api.endheaders()
    response = fake_api.getresponse()

    assert response.status == 413
    assert _json(response) == {"message": "Request Entity Too Large"}


def test_a_local_route_is_answered_by_the_adapter_alone(fake_deployment: Deployment) -> None:
    api = LocalApi(fake_deployment)
    api.add_local_route(
        "POST",
        "/_local/thing",
        lambda request: HttpResponse(status=202, headers=(), body=request.body[::-1]),
    )

    def ask(method: str, path: str) -> HttpResponse:
        return api.handle(
            HttpRequest(
                method=method,
                path=path,
                query_string="",
                headers=(),
                body=b"abc",
                source_ip="127.0.0.1",
            )
        )

    assert (ask("POST", "/_local/thing").status, ask("POST", "/_local/thing").body) == (202, b"cba")
    # Only that method and that path: the rest is still the deployment's to answer.
    assert ask("GET", "/_local/thing").status == 404
    assert ask("POST", "/_local/thing/more").status == 404
    assert ask("POST", "/v1/echo/1").status == 201


def test_a_crashing_local_route_is_a_bare_500(fake_deployment: Deployment) -> None:
    def crash(request: HttpRequest) -> HttpResponse:
        raise RuntimeError("secret detail that must not reach the caller")

    api = LocalApi(fake_deployment)
    api.add_local_route("GET", "/_local/crash", crash)

    answer = api.handle(
        HttpRequest(
            method="GET",
            path="/_local/crash",
            query_string="",
            headers=(),
            body=b"",
            source_ip="127.0.0.1",
        )
    )

    assert (answer.status, json.loads(answer.body)) == (500, {"message": "Internal Server Error"})
