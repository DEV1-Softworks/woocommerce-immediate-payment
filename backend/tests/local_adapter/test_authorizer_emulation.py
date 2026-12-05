"""Routes guarded by a Lambda authorizer must behave as they do behind API Gateway."""

import json
import types
from typing import Any

import pytest

from cobro_inmediato.deployment import Deployment, parse_deployment
from local_adapter.events import HttpRequest
from local_adapter.server import HttpResponse, LocalApi

SEEN: list[dict[str, Any]] = []


def _guard(event: dict[str, Any], context: Any) -> Any:
    SEEN.append(event)
    verdict = event["headers"]["x-verdict"]
    if verdict == "crash":
        raise RuntimeError("the authorizer broke")
    if verdict == "allow":
        return {"isAuthorized": True, "context": {"store_id": "st_1", "body_sha256": "abc"}}
    if verdict == "truthy":
        return {"isAuthorized": "yes"}
    if verdict == "nonsense":
        return "allow"
    return {"isAuthorized": False, "context": {"store_id": "st_1"}}


def _echo(event: dict[str, Any], context: Any) -> dict[str, Any]:
    return {"statusCode": 200, "body": json.dumps(event)}


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> LocalApi:
    SEEN.clear()
    for name, handler in {"guard": _guard, "echo": _echo}.items():
        module = types.ModuleType(f"fake_guarded_{name}")
        module.handler = handler  # type: ignore[attr-defined]
        monkeypatch.setitem(__import__("sys").modules, module.__name__, module)
    deployment: Deployment = parse_deployment(
        {
            "table": {
                "partition_key": "pk",
                "sort_key": "sk",
                "ttl_attribute": "ttl",
                "indexes": [],
            },
            "credential_purposes": ["pey_api_key"],
            "functions": {
                "guard": {"module": "fake_guarded_guard"},
                "echo": {"module": "fake_guarded_echo"},
            },
            "authorizers": {
                "store": {"function": "guard", "identity_headers": ["x-verdict", "x-id"]}
            },
            "routes": [
                {"method": "POST", "path": "/v1/things/{id}", "function": "echo", "auth": "store"},
                {"method": "POST", "path": "/v1/open", "function": "echo", "auth": "none"},
            ],
        }
    )
    return LocalApi(deployment)


def call(api: LocalApi, path: str, **headers: str) -> HttpResponse:
    return api.handle(
        HttpRequest(
            method="POST",
            path=path,
            query_string="a=1",
            headers=(("Host", "localhost"), ("Content-Type", "application/json"), *headers.items()),
            body=b'{"secret": "in the body"}',
            source_ip="127.0.0.1",
        )
    )


def test_an_allowed_request_reaches_the_function_with_the_authorizer_context(api: LocalApi) -> None:
    response = call(api, "/v1/things/7", **{"X-Verdict": "allow", "X-Id": "1"})

    event = json.loads(response.body)
    assert response.status == 200
    assert event["requestContext"]["authorizer"] == {
        "lambda": {"store_id": "st_1", "body_sha256": "abc"}
    }
    assert event["body"] == '{"secret": "in the body"}'


def test_the_authorizer_gets_the_request_without_its_body(api: LocalApi) -> None:
    call(api, "/v1/things/7", **{"X-Verdict": "allow", "X-Id": "1"})

    [event] = SEEN
    assert "body" not in event
    assert "isBase64Encoded" not in event
    assert "in the body" not in json.dumps(event)
    assert event["type"] == "REQUEST"
    assert event["version"] == "2.0"
    assert event["routeKey"] == "POST /v1/things/{id}"
    assert event["rawPath"] == "/v1/things/7"
    assert event["rawQueryString"] == "a=1"
    assert event["pathParameters"] == {"id": "7"}
    assert event["requestContext"]["http"]["method"] == "POST"
    assert event["identitySource"] == ["allow", "1"]
    assert event["routeArn"].endswith("POST/v1/things/{id}")


@pytest.mark.parametrize("verdict", ["deny", "truthy", "nonsense"])
def test_anything_but_a_clear_yes_is_a_403(api: LocalApi, verdict: str) -> None:
    response = call(api, "/v1/things/7", **{"X-Verdict": verdict, "X-Id": "1"})

    assert response.status == 403
    assert json.loads(response.body) == {"message": "Forbidden"}


@pytest.mark.parametrize(
    "headers", [{}, {"X-Verdict": "allow"}, {"X-Id": "1"}, {"X-Verdict": "allow", "X-Id": ""}]
)
def test_without_an_identity_header_the_authorizer_is_not_even_called(
    api: LocalApi, headers: dict[str, str]
) -> None:
    response = call(api, "/v1/things/7", **headers)

    assert response.status == 401
    assert json.loads(response.body) == {"message": "Unauthorized"}
    assert SEEN == []


def test_a_crashing_authorizer_is_a_500_and_the_function_does_not_run(api: LocalApi) -> None:
    response = call(api, "/v1/things/7", **{"X-Verdict": "crash", "X-Id": "1"})

    assert response.status == 500
    assert json.loads(response.body) == {"message": "Internal Server Error"}


def test_a_public_route_has_no_authorizer_and_no_context(api: LocalApi) -> None:
    response = call(api, "/v1/open", **{"X-Verdict": "deny"})

    assert response.status == 200
    assert "authorizer" not in json.loads(response.body)["requestContext"]
    assert SEEN == []
