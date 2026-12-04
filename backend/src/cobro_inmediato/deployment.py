"""What the code expects from wherever it is deployed.

``deployment.json`` is the single description of the DynamoDB table's keys, the Lambda
functions, the HTTP routes that lead to them, the authorizers that guard those routes and
the purposes a stored credential can have. The CDK app builds the AWS resources from it and
the local adapter serves the same routes from it, so the two cannot drift apart.
"""

import json
import re
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import Any

HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})

# The auth mode of a public route. Any other mode is the name of an authorizer.
AUTH_NONE = "none"
_HEADER_NAME = re.compile(r"[a-z0-9-]+")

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
class Authorizer:
    """A Lambda authorizer: the function that decides, and the headers it cannot do without.

    API Gateway answers 401 by itself, without calling the function, when one of the
    identity headers is missing.
    """

    function: str
    identity_headers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Deployment:
    """The parsed, validated content of ``deployment.json``."""

    table: Table
    # Function name -> dotted module that defines its ``handler``.
    functions: dict[str, str]
    # Auth mode of a route -> the authorizer that guards it.
    authorizers: dict[str, Authorizer]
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
        authorizers={
            name: Authorizer(
                function=spec["function"], identity_headers=tuple(spec["identity_headers"])
            )
            for name, spec in raw.get("authorizers", {}).items()
        },
        routes=tuple(Route(**route) for route in raw["routes"]),
        credential_purposes=tuple(raw["credential_purposes"]),
    )

    purposes: tuple[Any, ...] = deployment.credential_purposes
    if not all(isinstance(purpose, str) and _PURPOSE.fullmatch(purpose) for purpose in purposes):
        raise DeploymentError("A credential purpose must be lower-case words joined by '_'.")
    if not purposes or len(purposes) != len(set(purposes)):
        raise DeploymentError("Credential purposes must be listed, once each.")

    for name, authorizer in deployment.authorizers.items():
        if name == AUTH_NONE or authorizer.function not in deployment.functions:
            raise DeploymentError(f"Authorizer {name!r} must name a function of its own.")
        headers: tuple[Any, ...] = authorizer.identity_headers
        if not headers or not all(
            isinstance(header, str) and _HEADER_NAME.fullmatch(header) for header in headers
        ):
            raise DeploymentError(f"Authorizer {name!r} needs lower-case identity headers.")
    guards = {authorizer.function for authorizer in deployment.authorizers.values()}

    route_keys = [route.route_key for route in deployment.routes]
    if len(route_keys) != len(set(route_keys)):
        raise DeploymentError("Two routes share the same method and path.")
    for route in deployment.routes:
        if route.method not in HTTP_METHODS:
            raise DeploymentError(f"Route {route.route_key!r} has an unsupported method.")
        if route.function not in deployment.functions or route.function in guards:
            raise DeploymentError(f"Route {route.route_key!r} names an unknown function.")
        if route.auth != AUTH_NONE and route.auth not in deployment.authorizers:
            raise DeploymentError(f"Route {route.route_key!r} has an unknown auth mode.")
        if not route.path.startswith("/v1/") or "+}" in route.path:
            raise DeploymentError(f"Route {route.route_key!r} must be a plain path under /v1/.")
    return deployment


@cache
def load_deployment() -> Deployment:
    """Return the deployment description packaged with the code."""
    text = resources.files(__package__).joinpath("deployment.json").read_text(encoding="utf-8")
    return parse_deployment(json.loads(text))
