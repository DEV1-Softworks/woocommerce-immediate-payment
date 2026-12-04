"""What the code expects from wherever it is deployed.

``deployment.json`` is the single description of the DynamoDB table's keys, the Lambda
functions, the HTTP routes that lead to them and the purposes a stored credential can
have. The CDK app builds the AWS resources from it and the local adapter serves the same
routes from it, so the two cannot drift apart.
"""

import json
import re
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import Any

HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})

# How a route authenticates its caller. Only public routes exist so far.
AUTH_MODES = frozenset({"none"})

_PURPOSE = re.compile(r"[a-z][a-z0-9]*(_[a-z0-9]+)*")


class DeploymentError(ValueError):
    """``deployment.json`` is inconsistent."""


@dataclass(frozen=True, slots=True)
class Index:
    """A global secondary index of the table."""

    name: str
    partition_key: str
    sort_key: str


@dataclass(frozen=True, slots=True)
class Table:
    """Key schema of the single DynamoDB table. Every key attribute is a string."""

    partition_key: str
    sort_key: str
    ttl_attribute: str
    indexes: tuple[Index, ...]


@dataclass(frozen=True, slots=True)
class Route:
    """An HTTP route and the function that serves it."""

    method: str
    path: str
    function: str
    auth: str

    @property
    def route_key(self) -> str:
        """The route key as API Gateway writes it, for example ``GET /v1/health``."""
        return f"{self.method} {self.path}"


@dataclass(frozen=True, slots=True)
class Deployment:
    """The parsed, validated content of ``deployment.json``."""

    table: Table
    # Function name -> dotted module that defines its ``handler``.
    functions: dict[str, str]
    routes: tuple[Route, ...]
    # The ``purpose`` values of the KMS encryption context (see ``credentials.py``). The KMS
    # key policy grants each function the purposes it needs, by these names.
    credential_purposes: tuple[str, ...]


def parse_deployment(raw: dict[str, Any]) -> Deployment:
    """Build a :class:`Deployment` from decoded JSON, rejecting inconsistent content."""
    table = raw["table"]
    deployment = Deployment(
        table=Table(
            partition_key=table["partition_key"],
            sort_key=table["sort_key"],
            ttl_attribute=table["ttl_attribute"],
            indexes=tuple(Index(**index) for index in table["indexes"]),
        ),
        functions={name: spec["module"] for name, spec in raw["functions"].items()},
        routes=tuple(Route(**route) for route in raw["routes"]),
        credential_purposes=tuple(raw["credential_purposes"]),
    )

    purposes: tuple[Any, ...] = deployment.credential_purposes
    if not all(isinstance(purpose, str) and _PURPOSE.fullmatch(purpose) for purpose in purposes):
        raise DeploymentError("A credential purpose must be lower-case words joined by '_'.")
    if not purposes or len(purposes) != len(set(purposes)):
        raise DeploymentError("Credential purposes must be listed, once each.")

    route_keys = [route.route_key for route in deployment.routes]
    if len(route_keys) != len(set(route_keys)):
        raise DeploymentError("Two routes share the same method and path.")
    for route in deployment.routes:
        if route.method not in HTTP_METHODS:
            raise DeploymentError(f"Route {route.route_key!r} has an unsupported method.")
        if route.function not in deployment.functions:
            raise DeploymentError(f"Route {route.route_key!r} names an unknown function.")
        if route.auth not in AUTH_MODES:
            raise DeploymentError(f"Route {route.route_key!r} has an unknown auth mode.")
        if not route.path.startswith("/v1/") or "+}" in route.path:
            raise DeploymentError(f"Route {route.route_key!r} must be a plain path under /v1/.")
    return deployment


@cache
def load_deployment() -> Deployment:
    """Return the deployment description packaged with the code."""
    text = resources.files(__package__).joinpath("deployment.json").read_text(encoding="utf-8")
    return parse_deployment(json.loads(text))
