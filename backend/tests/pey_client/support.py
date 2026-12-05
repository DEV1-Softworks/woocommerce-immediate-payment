"""Helpers shared by the Pey client tests: a scripted Pey and response builders."""

import json
from typing import Any

import httpx

from pey_client import PeyClient

# Not a real key: Pey's are issued in its portal and never enter this repository.
API_KEY = "unit-test-api-key"


def json_response(
    status: int, payload: Any, *, headers: dict[str, str] | None = None
) -> httpx.Response:
    return httpx.Response(status, json=payload, headers=headers)


def pey_error(
    status: int,
    error_type: str,
    *,
    message: str = "Something went wrong",
    request_id: str | None = "req-123",
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return json_response(
        status,
        {"error": {"message": message, "type": error_type, "requestId": request_id}},
        headers=headers,
    )


class Script:
    """A pretend Pey that answers each request with the next step of a script.

    A step is a response to return or an exception to raise; the last step repeats. Time is
    simulated: ``sleep`` and ``seconds_per_request`` move a clock the client reads, so
    retries and the time budget can be tested without waiting.
    """

    def __init__(
        self, *steps: httpx.Response | Exception, seconds_per_request: float = 0.0
    ) -> None:
        self._steps = steps
        self._seconds_per_request = seconds_per_request
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []
        self.now = 1000.0

    def client(self) -> PeyClient:
        return PeyClient(
            API_KEY,
            transport=httpx.MockTransport(self._handle),
            sleep=self._sleep,
            clock=lambda: self.now,
        )

    def body(self, index: int = 0) -> Any:
        """The JSON body of a request, numbers read the standard way."""
        return json.loads(self.requests[index].content)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.now += self._seconds_per_request
        step = self._steps[min(len(self.requests), len(self._steps)) - 1]
        if isinstance(step, Exception):
            raise step
        # A fresh object each time: the client may receive the same step more than once.
        return httpx.Response(step.status_code, headers=step.headers, content=step.content)

    def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
