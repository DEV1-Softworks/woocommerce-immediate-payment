"""The deployment description must be consistent and point at real handlers."""

import copy
import importlib
import json
from importlib import resources
from typing import Any

import pytest

from cobro_inmediato.deployment import DeploymentError, load_deployment, parse_deployment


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
    assert deployment.credential_purposes == ("pey_api_key", "pey_webhook_secret")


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
