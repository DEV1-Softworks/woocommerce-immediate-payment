"""What the client tells CloudWatch about Pey: one line per attempt, and nothing private."""

import json
from decimal import Decimal
from typing import Any

import httpx
import pytest
from aws_lambda_powertools.metrics import EphemeralMetrics

from pey_client import PeyApiError, PeyServerError, PeyTransportError, metrics
from tests.pey_client.support import API_KEY, Script, json_response, pey_error

NAMESPACE = "CobroInmediato"
QR = json_response(201, {"id": "AB12CD34EF", "qrString": "the text of a qr"})
TRANSACTION = json_response(
    200,
    {
        "id": "01HXYZTXN1234567890ABCDE00",
        "status": "PAID",
        "amount": 100,
        "amountBreakdown": {"base": 100, "tip": 0, "fee": 0},
        "metadata": {"clabe": "012180001234567897", "senderName": "A PAYER"},
    },
)


@pytest.fixture
def deployed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The two settings every deployed function has."""
    monkeypatch.setenv(metrics.NAMESPACE_VARIABLE, NAMESPACE)
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "charges")


def _published(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]


def _create_qr(script: Script) -> Any:
    with script.client() as client:
        return client.create_qr(amount=Decimal("1.00"), concept="Pedido 1", expiration_seconds=600)


def _get_transaction(script: Script) -> Any:
    with script.client() as client:
        return client.get_transaction("01HXYZTXN1234567890ABCDE00")


@pytest.mark.usefixtures("deployed")
def test_an_answered_request_is_one_attempt_and_no_failure(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _create_qr(Script(QR))

    (line,) = _published(capsys)
    assert line["_aws"]["CloudWatchMetrics"] == [
        {
            "Namespace": NAMESPACE,
            "Dimensions": [["service"]],
            "Metrics": [
                {"Name": metrics.ATTEMPTS, "Unit": "Count"},
                {"Name": metrics.FAILURES, "Unit": "Count"},
            ],
        }
    ]
    assert line[metrics.ATTEMPTS] == [1.0]
    assert line[metrics.FAILURES] == [0.0]
    # One series for the whole backend, not one for each function.
    assert line["service"] == metrics.SERVICE


@pytest.mark.usefixtures("deployed")
@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_a_5xx_is_a_failure(status: int, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(PeyServerError):
        _create_qr(Script(pey_error(status, "INTERNAL_ERROR")))

    (line,) = _published(capsys)
    assert (line[metrics.ATTEMPTS], line[metrics.FAILURES]) == ([1.0], [1.0])


@pytest.mark.usefixtures("deployed")
@pytest.mark.parametrize(
    "failure",
    [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("x")],
    ids=["refused", "timeout", "dropped"],
)
def test_no_response_is_a_failure(failure: Exception, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(PeyTransportError):
        _create_qr(Script(failure))

    (line,) = _published(capsys)
    assert (line[metrics.ATTEMPTS], line[metrics.FAILURES]) == ([1.0], [1.0])


@pytest.mark.usefixtures("deployed")
@pytest.mark.parametrize(
    ("status", "error_type"),
    [
        (400, "INVALID_REQUEST"),
        (400, "AUTH_ERROR"),
        (404, "NOT_FOUND"),
        (429, "CALL_LIMIT_REACHED"),
    ],
)
def test_pey_refusing_a_request_is_pey_answering(
    status: int, error_type: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(PeyApiError):
        _create_qr(Script(pey_error(status, error_type)))

    (line,) = _published(capsys)
    assert (line[metrics.ATTEMPTS], line[metrics.FAILURES]) == ([1.0], [0.0])


@pytest.mark.usefixtures("deployed")
def test_every_try_of_a_get_is_counted(capsys: pytest.CaptureFixture[str]) -> None:
    script = Script(pey_error(503, "SERVICE_UNAVAILABLE"), httpx.ReadTimeout("slow"), TRANSACTION)

    _get_transaction(script)

    assert len(script.requests) == 3
    assert [line[metrics.FAILURES] for line in _published(capsys)] == [[1.0], [1.0], [0.0]]


@pytest.mark.usefixtures("deployed")
def test_a_line_says_nothing_about_the_store_the_request_or_the_payer(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _create_qr(Script(QR))
    _get_transaction(Script(TRANSACTION))

    output = capsys.readouterr().out
    for private in (
        API_KEY,
        "Pedido 1",
        "the text of a qr",
        "AB12CD34EF",
        "01HXYZTXN1234567890ABCDE00",
        "012180001234567897",
        "A PAYER",
        "codi",
        "transaction",
    ):
        assert private not in output
    for line in output.splitlines():
        assert set(json.loads(line)) == {"_aws", "service", metrics.ATTEMPTS, metrics.FAILURES}


def test_nothing_is_published_where_no_namespace_is_set(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(metrics.NAMESPACE_VARIABLE, raising=False)
    _create_qr(Script(QR))
    monkeypatch.setenv(metrics.NAMESPACE_VARIABLE, "  ")
    _create_qr(Script(QR))

    assert capsys.readouterr().out == ""


@pytest.mark.usefixtures("deployed")
def test_metrics_can_be_turned_off_the_way_powertools_documents(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("POWERTOOLS_METRICS_DISABLED", "true")

    _create_qr(Script(QR))

    assert capsys.readouterr().out == ""


@pytest.mark.usefixtures("deployed")
def test_a_metric_that_cannot_be_published_does_not_change_the_call(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(self: EphemeralMetrics, *args: object, **kwargs: object) -> None:
        raise RuntimeError(f"cannot publish for {API_KEY}")

    monkeypatch.setattr(EphemeralMetrics, "flush_metrics", broken)
    script = Script(QR)

    # After a POST the caller must still learn what Pey created: it is never sent again.
    created = _create_qr(script)

    assert created.id == "AB12CD34EF"
    assert len(script.requests) == 1
    assert capsys.readouterr().out == ""
    assert "Pey metrics could not be published (RuntimeError)" in caplog.text
    assert API_KEY not in caplog.text
