"""The API key, the payer's data and the bodies of the exchange stay out of sight.

Security rule 1: the Pey API key never appears in logs, traces or error messages. These
tests turn every logger up to DEBUG, drive the client through successes and every kind of
failure, and then look for the key everywhere a log pipeline or an error tracker could
pick it up: log records, exception text, exception attributes, chained exceptions and the
local variables of the frames in a traceback.
"""

import http.server
import json
import logging
import socket
import threading
import traceback
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from types import TracebackType
from typing import Any, cast

import httpx
import pytest

import pey_client
from pey_client import (
    FakePeyApi,
    FakePeyClient,
    PeyAuthError,
    PeyClient,
    PeyError,
    PeyServerError,
    PeyTransportError,
)
from tests.pey_client.support import API_KEY, Script, json_response, pey_error

PHONE = "5587654321"
CLABE = "012180001234567897"
CONCEPT = "Pedido confidencial 77"
TRANSACTION = {
    "id": "01TX",
    "status": "PAID",
    "amount": 1,
    "metadata": {"clabe": CLABE, "externalMetadata": {"charge_id": "chg_1"}},
}
PRIVATE = (API_KEY, PHONE, CLABE, CONCEPT)
CLIENT_PACKAGE = Path(pey_client.__file__).parent


def everything_logged(caplog: pytest.LogCaptureFixture) -> str:
    """The formatted records plus their raw fields, where ``extra`` values live."""
    return caplog.text + "".join(repr(vars(record)) for record in caplog.records)


def everything_in(error: BaseException) -> str:
    """Whatever a logger could print about an exception: text, attributes, traceback."""
    parts = [str(error), repr(error), repr(vars(error)), repr(error.args)]
    parts += traceback.format_exception(error)
    return "".join(parts)


def client_frame_locals(error: BaseException) -> str:
    """The local variables of the client's frames in a traceback.

    Error trackers capture these. The arguments of the call are there by nature (the caller
    passed them in); the API key, which the client holds on its own, must not be.
    """
    parts = []
    trace: TracebackType | None = error.__traceback__
    while trace is not None:
        if Path(trace.tb_frame.f_code.co_filename).parent == CLIENT_PACKAGE:
            parts.append(repr(trace.tb_frame.f_locals))
        trace = trace.tb_next
    assert parts, "the error was not raised from the client"
    return "".join(parts)


def create_push(client: PeyClient) -> object:
    return client.create_push(
        amount=Decimal("1.00"), phone_number=PHONE, concept=CONCEPT, expiration_seconds=360
    )


def get_transaction(client: PeyClient) -> object:
    return client.get_transaction("01TX")


STEPS: dict[str, httpx.Response | Exception] = {
    "success": json_response(200, {"transactionId": "01TX", "codiId": "1"}),
    "rejected, with the phone echoed back": pey_error(
        400, "INVALID_PARAMETER", message=f"phoneNumber {PHONE} is not enrolled"
    ),
    "unauthorized": json_response(401, {"message": f"Invalid key {API_KEY}"}),
    "rate limited": pey_error(429, "CALL_LIMIT_REACHED", headers={"Retry-After": "1"}),
    "server error": pey_error(500, "INTERNAL_SERVER_ERROR", message=f"failed for {API_KEY}"),
    "not json": httpx.Response(200, content=f"<html>{API_KEY} {PHONE}</html>".encode()),
    "malformed": json_response(200, {"transactionId": {"phone": PHONE, "clabe": CLABE}}),
    "redirect": httpx.Response(302, headers={"Location": f"https://x.example/?k={API_KEY}"}),
    "connection refused": httpx.ConnectError(f"refused {API_KEY}"),
    "read timeout": httpx.ReadTimeout(f"timed out {API_KEY}"),
    "connection dropped": httpx.RemoteProtocolError(f"dropped {API_KEY}"),
}


@pytest.mark.parametrize("name", STEPS)
def test_nothing_private_is_logged_or_carried_by_an_error(
    name: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    script = Script(STEPS[name], json_response(200, TRANSACTION))
    raised: list[PeyError] = []

    with script.client() as client:
        for call in (create_push, get_transaction):
            try:
                call(client)
            except PeyError as caught:
                raised.append(caught)

    assert script.requests, "the exchange must have happened for this test to mean anything"
    assert caplog.records, "the client must have logged for this test to mean anything"
    logged = everything_logged(caplog)
    for private in PRIVATE:
        assert private not in logged
    for error in raised:
        for private in PRIVATE:
            assert private not in everything_in(error)
        assert API_KEY not in client_frame_locals(error)
        # Nothing from httpx rides along: its exceptions reference the request, whose
        # headers hold the key.
        assert error.__cause__ is None
        assert error.__context__ is None


def test_the_log_says_what_happened_without_saying_to_whom(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="pey_client")
    script = Script(pey_error(503, "SERVICE_UNAVAILABLE", request_id="req-9"), TRANSACTION_OK)

    script.client().get_transaction("01TX")

    messages = [record.getMessage() for record in caplog.records]
    assert messages == [
        "Pey GET /transaction/{id} -> 503 (type=SERVICE_UNAVAILABLE, requestId=req-9)",
        "Pey GET /transaction/{id} will be retried (attempt 1 of 3)",
        "Pey GET /transaction/{id} -> 200",
    ]
    failed = cast("Any", caplog.records[0])
    assert failed.levelno == logging.WARNING
    assert (failed.pey_operation, failed.pey_status) == ("GET /transaction/{id}", 503)
    assert (failed.pey_error_type, failed.pey_request_id) == ("SERVICE_UNAVAILABLE", "req-9")
    assert failed.pey_attempt == 1
    assert caplog.records[2].levelno == logging.DEBUG


TRANSACTION_OK = json_response(200, TRANSACTION)


def test_the_client_does_not_show_its_key() -> None:
    client = PeyClient(API_KEY)
    fake = FakePeyClient(API_KEY, api=FakePeyApi())

    assert repr(client) == "PeyClient(mode='live')"
    assert repr(fake) == "FakePeyClient(mode='fake')"
    for instance in (client, fake):
        assert API_KEY not in str(instance)
        assert API_KEY not in repr(vars(instance))
        assert API_KEY not in repr(cast("Any", instance)._http.headers)
        instance.close()


def test_the_fake_does_not_keep_or_show_the_key(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    api = FakePeyApi()

    with FakePeyClient(API_KEY, api=api) as client:
        qr = client.create_qr(amount=Decimal("1.00"), concept=CONCEPT, expiration_seconds=600)
        payment = api.pay_qr(qr.id)
        client.get_transaction(payment.transaction_id)
    with FakePeyClient("invalid-key-for-test", api=api) as rejected, pytest.raises(PeyAuthError):
        rejected.validate_api_key()

    assert API_KEY not in repr(vars(api))
    assert API_KEY not in repr(payment)
    assert API_KEY not in everything_logged(caplog)
    assert "invalid-key-for-test" not in everything_logged(caplog)


# --- Over a real socket ----------------------------------------------------------


class _Recorder(http.server.BaseHTTPRequestHandler):
    """Answers like Pey would and remembers the Authorization header it was sent."""

    seen: list[str]

    def _answer(self) -> None:
        self.seen.append(self.headers.get("Authorization", ""))
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path.startswith("/transaction/"):
            status, payload = 200, TRANSACTION
        else:
            status, payload = (
                500,
                {
                    "error": {
                        "type": "INTERNAL_SERVER_ERROR",
                        "requestId": "req-1",
                        "message": "Error creating CoDi push notification",
                    }
                },
            )
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _answer  # noqa: N815 - the name http.server looks up
    do_POST = _answer  # noqa: N815

    def log_message(self, format: str, *args: Any) -> None:
        """Silence the default access log on stderr."""


class _ToLocalPort(httpx.BaseTransport):
    """Sends requests meant for api.pey.mx to a local port, through the real HTTP stack."""

    def __init__(self, port: int) -> None:
        self._port = port
        self._inner = httpx.HTTPTransport(retries=0)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self._port)
        return self._inner.handle_request(request)

    def close(self) -> None:
        self._inner.close()


@pytest.fixture
def local_pey() -> Iterator[tuple[int, list[str]]]:
    seen: list[str] = []
    handler = type("Recorder", (_Recorder,), {"seen": seen})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_the_key_travels_in_the_header_and_nowhere_else_with_debug_logging_on(
    local_pey: tuple[int, list[str]], caplog: pytest.LogCaptureFixture
) -> None:
    port, seen = local_pey
    caplog.set_level(logging.DEBUG)

    with PeyClient(API_KEY, transport=_ToLocalPort(port), sleep=lambda _: None) as client:
        transaction = client.get_transaction("01TX")
        with pytest.raises(PeyServerError) as error:
            create_push(client)

    assert transaction.is_paid
    assert seen == [f"Bearer {API_KEY}", f"Bearer {API_KEY}"]
    # httpx and httpcore really were logging at DEBUG, wire events included.
    loggers = {record.name.split(".")[0] for record in caplog.records}
    assert {"pey_client", "httpx", "httpcore"} <= loggers
    logged = everything_logged(caplog)
    for private in PRIVATE:
        assert private not in logged
    for private in PRIVATE:
        assert private not in everything_in(error.value)
    assert API_KEY not in client_frame_locals(error.value)


def test_a_real_connection_failure_does_not_carry_the_request_along(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    with socket.socket() as placeholder:
        placeholder.bind(("127.0.0.1", 0))
        closed_port = placeholder.getsockname()[1]

    with (
        PeyClient(API_KEY, transport=_ToLocalPort(closed_port)) as client,
        pytest.raises(PeyTransportError) as error,
    ):
        create_push(client)

    assert error.value.request_sent is False
    assert error.value.kind == "ConnectError"
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert API_KEY not in everything_in(error.value)
    assert API_KEY not in client_frame_locals(error.value)
    assert API_KEY not in everything_logged(caplog)
