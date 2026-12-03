"""The health endpoint."""

import json
from datetime import UTC, datetime

from cobro_inmediato.deployment import load_deployment
from cobro_inmediato.handlers import status
from local_adapter.events import HttpRequest, build_event, match_route
from local_adapter.server import LocalLambdaContext


def test_health_answers_ok_and_nothing_else() -> None:
    request = HttpRequest(
        method="GET",
        path="/v1/health",
        query_string="",
        headers=(("Host", "localhost"),),
        body=b"",
        source_ip="127.0.0.1",
    )
    match = match_route(load_deployment().routes, request.method, request.path)
    assert match is not None
    route, parameters = match
    event = build_event(request, route, parameters, datetime.now(UTC))

    response = status.handler(event, LocalLambdaContext(function_name="status"))  # type: ignore[arg-type]

    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {"status": "ok"}
