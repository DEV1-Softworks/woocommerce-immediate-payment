"""What the code expects from wherever it is deployed.

``deployment.json`` is the single description of the DynamoDB table's keys, the Lambda
functions, the HTTP routes that lead to them, the authorizers that guard those routes, the
queues and schedules that run the functions no route leads to, and the purposes a stored
credential can have. The CDK app builds the AWS resources from it and the local adapter
serves the same routes and runs the same consumers from it, so the two cannot drift apart.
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
_QUEUE_NAME = re.compile(r"[a-z][a-z0-9]*(_[a-z0-9]+)*")
# What SQS allows for a Lambda consumer of a standard queue without a batching window.
MAX_BATCH_SIZE = 10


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
class Queue:
    """An SQS queue, the one function that consumes it and how hard a message is tried.

    A message that was received ``max_receives`` times without being deleted goes to the
    queue's dead-letter queue.
    """

    consumer: str
    batch_size: int
    max_receives: int


@dataclass(frozen=True, slots=True)
class Deployment:
    """The parsed, validated content of ``deployment.json``."""

    table: Table
    # Function name -> dotted module that defines its ``handler``.
    functions: dict[str, str]
    # Auth mode of a route -> the authorizer that guards it.
    authorizers: dict[str, Authorizer]
    routes: tuple[Route, ...]
    # Queue name -> the queue. ``queues.py`` holds the names the code uses.
    queues: dict[str, Queue]
    # Function name -> every how many minutes it runs, with no event worth reading.
    schedules: dict[str, int]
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
        queues={name: Queue(**spec) for name, spec in raw.get("queues", {}).items()},
        schedules={name: spec["every_minutes"] for name, spec in raw.get("schedules", {}).items()},
        credential_purposes=tuple(raw["credential_purposes"]),
    )

    _check_purposes(deployment)
    guards = _check_authorizers(deployment)
    _check_routes(deployment, guards)
    _check_runners(deployment, guards)
    return deployment


def _check_purposes(deployment: Deployment) -> None:
    purposes: tuple[Any, ...] = deployment.credential_purposes
    if not all(isinstance(purpose, str) and _PURPOSE.fullmatch(purpose) for purpose in purposes):
        raise DeploymentError("A credential purpose must be lower-case words joined by '_'.")
    if not purposes or len(purposes) != len(set(purposes)):
        raise DeploymentError("Credential purposes must be listed, once each.")


def _check_authorizers(deployment: Deployment) -> set[str]:
    """Check the authorizers and return the functions that are one."""
    for name, authorizer in deployment.authorizers.items():
        if name == AUTH_NONE or authorizer.function not in deployment.functions:
            raise DeploymentError(f"Authorizer {name!r} must name a function of its own.")
        headers: tuple[Any, ...] = authorizer.identity_headers
        if not headers or not all(
            isinstance(header, str) and _HEADER_NAME.fullmatch(header) for header in headers
        ):
            raise DeploymentError(f"Authorizer {name!r} needs lower-case identity headers.")
    return {authorizer.function for authorizer in deployment.authorizers.values()}


def _check_routes(deployment: Deployment, guards: set[str]) -> None:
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


def _check_runners(deployment: Deployment, guards: set[str]) -> None:
    """A function is run by one thing: routes, one queue or one schedule."""
    taken = guards | {route.function for route in deployment.routes}
    for name, queue in deployment.queues.items():
        if not _QUEUE_NAME.fullmatch(name):
            raise DeploymentError(f"Queue {name!r} must be lower-case words joined by '_'.")
        if queue.consumer not in deployment.functions or queue.consumer in taken:
            raise DeploymentError(f"Queue {name!r} needs a consumer function of its own.")
        if not _is_count(queue.batch_size, MAX_BATCH_SIZE) or not _is_count(queue.max_receives):
            raise DeploymentError(f"Queue {name!r} has an invalid batch size or receive count.")
        taken.add(queue.consumer)
    for function, minutes in deployment.schedules.items():
        if function not in deployment.functions or function in taken:
            raise DeploymentError(f"Schedule {function!r} must name a function of its own.")
        if not _is_count(minutes):
            raise DeploymentError(f"Schedule {function!r} must run every whole minutes.")


def _is_count(value: object, at_most: int = 1000) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= at_most


@cache
def load_deployment() -> Deployment:
    """Return the deployment description packaged with the code."""
    text = resources.files(__package__).joinpath("deployment.json").read_text(encoding="utf-8")
    return parse_deployment(json.loads(text))
