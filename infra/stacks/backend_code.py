"""Reads the backend's source tree: its deployment description and a hash of its code.

``backend/src/cobro_inmediato/deployment.json`` is shared with the backend and its local
adapter, so the AWS resources built here always match what the code expects.
"""

import hashlib
import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"
SOURCE_DIR = BACKEND_DIR / "src"
DEPLOYMENT_FILE = SOURCE_DIR / "cobro_inmediato" / "deployment.json"

# Bump when the bundling steps in backend_function.py change, to force new Lambda packages.
BUNDLING_RECIPE = "1"


@dataclass(frozen=True, slots=True)
class IndexSpec:
    name: str
    partition_key: str
    sort_key: str


@dataclass(frozen=True, slots=True)
class TableSpec:
    partition_key: str
    sort_key: str
    ttl_attribute: str
    indexes: tuple[IndexSpec, ...]


@dataclass(frozen=True, slots=True)
class RouteSpec:
    method: str
    path: str
    function: str
    auth: str


@dataclass(frozen=True, slots=True)
class AuthorizerSpec:
    function: str
    # API Gateway refuses a request that lacks one of these, without calling the function.
    identity_headers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class QueueSpec:
    # The one function that consumes the queue.
    consumer: str
    batch_size: int
    # Receives after which a message goes to the dead-letter queue.
    max_receives: int


@dataclass(frozen=True, slots=True)
class DeploymentSpec:
    table: TableSpec
    # Function name -> dotted module that defines its ``handler``.
    functions: dict[str, str]
    # Auth mode of a route -> the Lambda authorizer that guards it. "none" has none.
    authorizers: dict[str, AuthorizerSpec]
    routes: tuple[RouteSpec, ...]
    # Queue name -> the queue and its consumer.
    queues: dict[str, QueueSpec]
    # Function name -> every how many minutes it runs.
    schedules: dict[str, int]
    # The kinds of store credential: the ``purpose`` values of the KMS encryption context.
    credential_purposes: tuple[str, ...]


@cache
def load_deployment() -> DeploymentSpec:
    raw = json.loads(DEPLOYMENT_FILE.read_text(encoding="utf-8"))
    table = raw["table"]
    return DeploymentSpec(
        table=TableSpec(
            partition_key=table["partition_key"],
            sort_key=table["sort_key"],
            ttl_attribute=table["ttl_attribute"],
            indexes=tuple(IndexSpec(**index) for index in table["indexes"]),
        ),
        functions={name: spec["module"] for name, spec in raw["functions"].items()},
        authorizers={
            name: AuthorizerSpec(
                function=spec["function"], identity_headers=tuple(spec["identity_headers"])
            )
            for name, spec in raw["authorizers"].items()
        },
        routes=tuple(RouteSpec(**route) for route in raw["routes"]),
        queues={name: QueueSpec(**spec) for name, spec in raw["queues"].items()},
        schedules={name: spec["every_minutes"] for name, spec in raw["schedules"].items()},
        credential_purposes=tuple(raw["credential_purposes"]),
    )


@cache
def source_hash() -> str:
    """Hash of everything that ends up in a Lambda package: the code and the locked deps.

    Used as the asset hash so it is the same on every machine and changes only when the
    package would. The default would also hash ``.venv`` and tool caches.
    """
    files = [BACKEND_DIR / "pyproject.toml", BACKEND_DIR / "uv.lock"]
    files += sorted(
        path
        for path in SOURCE_DIR.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
    )
    digest = hashlib.sha256(BUNDLING_RECIPE.encode())
    for path in files:
        digest.update(path.relative_to(BACKEND_DIR).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()
