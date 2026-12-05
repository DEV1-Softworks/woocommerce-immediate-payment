"""The deployment description must be consistent and point at real handlers."""

import copy
import importlib
import json
from importlib import resources
from typing import Any

import pytest

from cobro_inmediato import queues
from cobro_inmediato.deployment import DeploymentError, Queue, load_deployment, parse_deployment
from cobro_inmediato.store_auth import (
    HEADER_CONTENT_HASH,
    HEADER_ID,
    HEADER_SIGNATURE,
    HEADER_STORE,
    HEADER_TIMESTAMP,
)


def _raw() -> dict[str, Any]:
    text = resources.files("cobro_inmediato").joinpath("deployment.json").read_text("utf-8")
    raw: dict[str, Any] = json.loads(text)
    return raw


def test_packaged_deployment_loads() -> None:
    deployment = load_deployment()

    assert deployment.table.partition_key == "pk"
    assert deployment.table.sort_key == "sk"
    assert deployment.table.ttl_attribute == "ttl"
    assert [index.name for index in deployment.table.indexes] == ["gsi1"]
    assert "GET /v1/health" in {route.route_key for route in deployment.routes}
    assert deployment.credential_purposes == (
        "pey_api_key",
        "pey_webhook_secret",
        "store_secret",
        "notify_secret",
    )


def test_store_routes_are_guarded_by_the_authorizer_and_connect_is_not() -> None:
    deployment = load_deployment()
    auth = {route.route_key: route.auth for route in deployment.routes}

    assert auth["POST /v1/stores/connect"] == "none"
    assert auth["GET /v1/health"] == "none"
    # Public: the health check, connecting (an onboarding code is its credential) and Pey's
    # webhooks (signed by Pey, which the function itself checks).
    assert {key for key, mode in auth.items() if mode == "none"} == {
        "GET /v1/health",
        "POST /v1/stores/connect",
        "POST /v1/pey/webhooks/{store_id}",
    }
    assert set(auth.values()) == {"none", "store"}
    authorizer = deployment.authorizers["store"]
    assert authorizer.function == "authorizer"
    assert set(authorizer.identity_headers) == {
        HEADER_STORE,
        HEADER_CONTENT_HASH,
        HEADER_ID,
        HEADER_TIMESTAMP,
        HEADER_SIGNATURE,
    }


@pytest.mark.parametrize(
    ("authorizers", "message"),
    [
        ({"store": {"function": "missing", "identity_headers": ["a"]}}, "function of its own"),
        ({"none": {"function": "authorizer", "identity_headers": ["a"]}}, "function of its own"),
        ({"store": {"function": "authorizer", "identity_headers": []}}, "identity headers"),
        (
            {"store": {"function": "authorizer", "identity_headers": ["Webhook-Id"]}},
            "identity headers",
        ),
        ({"store": {"function": "authorizer", "identity_headers": [5]}}, "identity headers"),
        ({}, "unknown auth mode"),
    ],
)
def test_inconsistent_authorizers_are_rejected(authorizers: dict[str, Any], message: str) -> None:
    raw = _raw()
    raw["authorizers"] = authorizers

    with pytest.raises(DeploymentError, match=message):
        parse_deployment(raw)


def test_an_authorizer_function_cannot_also_serve_a_route() -> None:
    raw = _raw()
    raw["routes"][0]["function"] = "authorizer"

    with pytest.raises(DeploymentError, match="unknown function"):
        parse_deployment(raw)


def test_every_function_module_defines_a_handler() -> None:
    for name, module_name in load_deployment().functions.items():
        module = importlib.import_module(module_name)

        assert callable(getattr(module, "handler", None)), name


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"method": "TRACE"}, "unsupported method"),
        ({"function": "missing"}, "unknown function"),
        ({"auth": "magic"}, "unknown auth mode"),
        ({"path": "/health"}, "under /v1/"),
        ({"path": "/v1/{proxy+}"}, "under /v1/"),
    ],
)
def test_inconsistent_routes_are_rejected(change: dict[str, str], message: str) -> None:
    raw = _raw()
    raw["routes"][0].update(change)

    with pytest.raises(DeploymentError, match=message):
        parse_deployment(raw)


def test_duplicate_routes_are_rejected() -> None:
    raw = _raw()
    raw["routes"].append(copy.deepcopy(raw["routes"][0]))

    with pytest.raises(DeploymentError, match="same method and path"):
        parse_deployment(raw)


@pytest.mark.parametrize(
    "purposes",
    [
        [],
        ["pey_api_key", "pey_api_key"],
        ["Pey_Api_Key"],
        ["pey api key"],
        ["pey-api-key"],
        ["_pey"],
        [""],
        [5],
    ],
)
def test_malformed_credential_purposes_are_rejected(purposes: list[Any]) -> None:
    raw = _raw()
    raw["credential_purposes"] = purposes

    with pytest.raises(DeploymentError, match=r"[Cc]redential purpose"):
        parse_deployment(raw)


# --- Queues and schedules -----------------------------------------------------------


def test_the_queues_and_the_schedule_are_the_ones_the_code_uses() -> None:
    deployment = load_deployment()

    assert deployment.queues == {
        queues.CONFIRMATIONS: Queue(consumer="confirmer", batch_size=5, max_receives=8),
        queues.NOTIFICATIONS: Queue(consumer="notifier", batch_size=5, max_receives=12),
    }
    assert deployment.schedules == {"sweeper": 1}


def test_a_function_is_run_by_routes_or_one_queue_or_one_schedule() -> None:
    deployment = load_deployment()
    by_route = {route.function for route in deployment.routes}
    by_queue = {queue.consumer for queue in deployment.queues.values()}
    by_schedule = set(deployment.schedules)
    guards = {authorizer.function for authorizer in deployment.authorizers.values()}

    runners = [by_route, by_queue, by_schedule, guards]
    assert sum(len(group) for group in runners) == len(set().union(*runners))
    assert set().union(*runners) == set(deployment.functions)


def test_a_deployment_without_queues_or_schedules_is_valid() -> None:
    raw = _raw()
    del raw["queues"]
    del raw["schedules"]

    deployment = parse_deployment(raw)

    assert deployment.queues == {}
    assert deployment.schedules == {}


@pytest.mark.parametrize(
    ("name", "spec", "message"),
    [
        ("work", {"consumer": "missing"}, "consumer function of its own"),
        ("work", {"consumer": "charges"}, "consumer function of its own"),
        ("work", {"consumer": "authorizer"}, "consumer function of its own"),
        ("work", {"consumer": "notifier"}, "consumer function of its own"),
        ("Work", {}, "lower-case words"),
        ("work-queue", {}, "lower-case words"),
        ("", {}, "lower-case words"),
        ("work", {"batch_size": 0}, "batch size or receive count"),
        ("work", {"batch_size": 11}, "batch size or receive count"),
        ("work", {"batch_size": "5"}, "batch size or receive count"),
        ("work", {"batch_size": True}, "batch size or receive count"),
        ("work", {"max_receives": 0}, "batch size or receive count"),
        ("work", {"max_receives": 2.5}, "batch size or receive count"),
    ],
)
def test_inconsistent_queues_are_rejected(name: str, spec: dict[str, Any], message: str) -> None:
    raw = _raw()
    raw["functions"]["worker"] = {"module": "cobro_inmediato.handlers.status"}
    raw["queues"][name] = {"consumer": "worker", "batch_size": 5, "max_receives": 3, **spec}

    with pytest.raises(DeploymentError, match=message):
        parse_deployment(raw)


@pytest.mark.parametrize(
    ("function", "minutes", "message"),
    [
        ("missing", 1, "function of its own"),
        ("charges", 1, "function of its own"),
        ("authorizer", 1, "function of its own"),
        ("confirmer", 1, "function of its own"),
        ("clock", 0, "whole minutes"),
        ("clock", 1.5, "whole minutes"),
        ("clock", "1", "whole minutes"),
    ],
)
def test_inconsistent_schedules_are_rejected(function: str, minutes: Any, message: str) -> None:
    raw = _raw()
    raw["functions"]["clock"] = {"module": "cobro_inmediato.handlers.status"}
    raw["schedules"] = {function: {"every_minutes": minutes}}

    with pytest.raises(DeploymentError, match=message):
        parse_deployment(raw)
