"""How the client reads Pey's answers: models, errors and what it does about failures."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime
from typing import Any, cast

import httpx
import pytest

from pey_client import (
    PeyApiError,
    PeyAuthError,
    PeyClient,
    PeyError,
    PeyForbiddenError,
    PeyNotFoundError,
    PeyProtocolError,
    PeyRateLimitError,
    PeyRequestError,
    PeyServerError,
    PeyTransportError,
)
from tests.pey_client.support import API_KEY, Script, json_response, pey_error

PAID_TRANSACTION = {
    "id": "01HXYZTXN1234567890ABCDE00",
    "status": "PAID",
    "amount": 102.5,
    "amountBreakdown": {"base": 100, "tip": 0, "fee": 2.5},
    "currency": "MXN",
    "paymentMethod": "CODI",
    "payableType": "API_CODI_QR",
    "payableId": "AB12CD34EF",
    "dateCreated": 1704067200,
    "datePaid": 1704067260,
    "metadata": {
        "clabe": "012180001234567897",
        "bankCode": 40012,
        "trackingKey": "0192191042",
        "externalMetadata": {"charge_id": "chg_1", "odd": 5},
    },
}

Call = Callable[[PeyClient], object]

GETS: dict[str, Call] = {
    "get_transaction": lambda c: c.get_transaction("01TX"),
    "list_qr_transactions": lambda c: c.list_qr_transactions("AB12CD34EF"),
    "get_payment_link": lambda c: c.get_payment_link("01LINK"),
    "validate_api_key": lambda c: c.validate_api_key(),
}
POSTS: dict[str, Call] = {
    "create_qr": lambda c: c.create_qr(
        amount=Decimal("1.00"), concept="Pedido 1", expiration_seconds=600
    ),
    "create_push": lambda c: c.create_push(
        amount=Decimal("1.00"),
        phone_number="5512345678",
        concept="Pedido 1",
        expiration_seconds=360,
    ),
    "create_payment_link": lambda c: c.create_payment_link(
        amount=Decimal("1.00"),
        success_url="https://tienda.example/gracias",
        back_url="https://tienda.example/pago",
    ),
}


# --- Models --------------------------------------------------------------------


def test_a_transaction_keeps_what_confirmation_needs_and_drops_the_payer_account() -> None:
    script = Script(json_response(200, PAID_TRANSACTION))

    transaction = script.client().get_transaction("01HXYZTXN1234567890ABCDE00")

    assert transaction.id == "01HXYZTXN1234567890ABCDE00"
    assert transaction.is_paid
    assert transaction.amount == Decimal("102.5")
    assert transaction.base_amount == Decimal(100)
    assert isinstance(transaction.amount, Decimal)
    assert isinstance(transaction.base_amount, Decimal)
    assert transaction.currency == "MXN"
    assert transaction.payment_method == "CODI"
    assert (transaction.payable_type, transaction.payable_id) == ("API_CODI_QR", "AB12CD34EF")
    assert transaction.date_created == datetime(2024, 1, 1, 0, 0, tzinfo=UTC)
    assert transaction.date_paid == datetime(2024, 1, 1, 0, 1, tzinfo=UTC)
    assert transaction.tracking_key == "0192191042"
    # Only string values are kept: Pey documents that it returns nothing else.
    assert transaction.external_metadata == {"charge_id": "chg_1"}
    assert "012180001234567897" not in repr(transaction)


def test_a_transaction_needs_only_its_id_status_and_amount() -> None:
    script = Script(json_response(200, {"id": "01TX", "status": "PENDING", "amount": 50}))

    transaction = script.client().get_transaction("01TX")

    assert not transaction.is_paid
    assert transaction.amount == Decimal(50)
    assert transaction.base_amount is None
    assert transaction.date_paid is None
    assert transaction.external_metadata == {}


@pytest.mark.parametrize("status", ["PENDING", "REFUNDED", "paid", "Paid", " PAID"])
def test_only_the_exact_status_paid_counts_as_paid(status: str) -> None:
    script = Script(json_response(200, {**PAID_TRANSACTION, "status": status}))

    assert not script.client().get_transaction("01TX").is_paid


def test_a_page_of_transactions_carries_its_token() -> None:
    script = Script(json_response(200, {"items": [PAID_TRANSACTION], "nextToken": "abc=="}))

    page = script.client().list_qr_transactions("AB12CD34EF")

    assert [item.id for item in page.items] == ["01HXYZTXN1234567890ABCDE00"]
    assert page.next_token == "abc=="


def test_a_payment_link_lists_its_payments() -> None:
    script = Script(
        json_response(
            200,
            {
                "id": "01LINK",
                "amount": 100.0,
                "status": "PAID",
                "clientReferenceId": "chg_1",
                "metadata": {"charge_id": "chg_1"},
                "remainingAmount": 0,
                "transactions": [
                    {
                        "transactionId": "01TX",
                        "paymentMethod": "CARD",
                        "datePaid": 1778639309,
                        "amount": 118.5,
                        "amountBreakdown": {"base": 100, "tip": 15, "fee": 3.5},
                        "applicationFee": None,
                    }
                ],
            },
        )
    )

    link = script.client().get_payment_link("01LINK")

    assert (link.id, link.status, link.amount) == ("01LINK", "PAID", Decimal("100.0"))
    assert link.remaining_amount == Decimal(0)
    assert link.client_reference_id == "chg_1"
    assert link.metadata == {"charge_id": "chg_1"}
    assert len(link.payments) == 1
    payment = link.payments[0]
    assert (payment.transaction_id, payment.payment_method) == ("01TX", "CARD")
    assert (payment.amount, payment.base_amount) == (Decimal("118.5"), Decimal(100))


def test_validating_a_key_never_reads_the_transactions_it_lists() -> None:
    script = Script(json_response(200, {"items": "not even a list"}))

    assert script.client().validate_api_key() is None  # type: ignore[func-returns-value]


MALFORMED: dict[str, tuple[Call, Any]] = {
    "qr without id": (POSTS["create_qr"], {"qrString": "x"}),
    "qr without string": (POSTS["create_qr"], {"id": "AB12CD34EF"}),
    "qr with empty string": (POSTS["create_qr"], {"id": "AB12CD34EF", "qrString": ""}),
    "qr that is a list": (POSTS["create_qr"], ["AB12CD34EF"]),
    "push without transaction": (POSTS["create_push"], {"codiId": "1"}),
    "push with a numeric id": (POSTS["create_push"], {"transactionId": 5}),
    "link without url": (POSTS["create_payment_link"], {"id": "01LINK"}),
    "link over http": (
        POSTS["create_payment_link"],
        {"id": "01LINK", "url": "http://app.pey.mx/payment-link/01LINK"},
    ),
    "link with a script url": (
        POSTS["create_payment_link"],
        {"id": "01LINK", "url": "javascript:alert(1)"},
    ),
    "transaction without status": (GETS["get_transaction"], {"id": "01TX", "amount": 1}),
    "transaction without amount": (GETS["get_transaction"], {"id": "01TX", "status": "PAID"}),
    "transaction with amount as text": (
        GETS["get_transaction"],
        {"id": "01TX", "status": "PAID", "amount": "1.00"},
    ),
    "transaction with amount true": (
        GETS["get_transaction"],
        {"id": "01TX", "status": "PAID", "amount": True},
    ),
    "transaction with a broken breakdown": (
        GETS["get_transaction"],
        {"id": "01TX", "status": "PAID", "amount": 1, "amountBreakdown": {"base": "1"}},
    ),
    "transaction with a date that is no timestamp": (
        GETS["get_transaction"],
        {"id": "01TX", "status": "PAID", "amount": 1, "datePaid": 1e30},
    ),
    "page without items": (GETS["list_qr_transactions"], {"nextToken": None}),
    "page with a broken item": (GETS["list_qr_transactions"], {"items": [{"id": "01TX"}]}),
    "link details without status": (GETS["get_payment_link"], {"id": "01LINK", "amount": 1}),
}


@pytest.mark.parametrize("name", MALFORMED)
def test_a_success_response_missing_what_we_need_is_a_protocol_error(name: str) -> None:
    call, payload = MALFORMED[name]
    script = Script(json_response(200, payload))

    with pytest.raises(PeyProtocolError):
        call(script.client())

    assert len(script.requests) == 1


@pytest.mark.parametrize("body", [b"", b"<html>Bad gateway</html>", b'{"id": ', b"NaN"])
def test_a_success_response_that_is_not_json_is_a_protocol_error(body: bytes) -> None:
    script = Script(httpx.Response(200, content=body))

    with pytest.raises(PeyProtocolError, match="not valid JSON"):
        script.client().get_transaction("01TX")


def test_a_protocol_error_names_the_field_and_never_its_value() -> None:
    script = Script(
        json_response(200, {"id": "01TX", "status": "PAID", "amount": "4152313412345678"})
    )

    with pytest.raises(PeyProtocolError) as error:
        script.client().get_transaction("01TX")

    assert str(error.value) == "GET /transaction/{id}: amount is not a number"


# --- Errors --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (pey_error(400, "INVALID_AMOUNT"), PeyRequestError),
        (pey_error(400, "INVALID_STATE"), PeyRequestError),
        (pey_error(409, "CONFLICT"), PeyRequestError),
        (pey_error(422, "WHATEVER"), PeyRequestError),
        # Pey reports some authentication failures as a 400 with this type.
        (pey_error(400, "AUTH_ERROR"), PeyAuthError),
        (json_response(401, {"message": "Unauthorized"}), PeyAuthError),
        (pey_error(401, "UNAUTHORIZED"), PeyAuthError),
        # No Pey envelope: the gateway in front of Pey denied the key.
        (json_response(403, {"Message": "User is not authorized"}), PeyAuthError),
        (httpx.Response(403, content=b"Forbidden"), PeyAuthError),
        (pey_error(403, "FORBIDDEN"), PeyForbiddenError),
        (pey_error(404, "NOT_FOUND"), PeyNotFoundError),
        (pey_error(429, "CALL_LIMIT_REACHED"), PeyRateLimitError),
        (pey_error(500, "INTERNAL_SERVER_ERROR"), PeyServerError),
        (pey_error(503, "SERVICE_UNAVAILABLE"), PeyServerError),
        (httpx.Response(502, content=b"<html>Bad gateway</html>"), PeyServerError),
    ],
)
def test_error_statuses_map_to_exception_classes(
    response: httpx.Response, expected: type[PeyApiError]
) -> None:
    script = Script(response)

    with pytest.raises(PeyApiError) as error:
        POSTS["create_qr"](script.client())

    assert type(error.value) is expected
    assert error.value.status_code == response.status_code
    assert error.value.operation == "POST /codi/qr"


def test_an_api_error_keeps_type_and_request_id_and_discards_peys_message() -> None:
    script = Script(
        pey_error(
            400,
            "INVALID_PARAMETER",
            message="phoneNumber 5512345678 must be a 10-digit string",
            request_id="abc123-def456",
        )
    )

    with pytest.raises(PeyRequestError) as error:
        POSTS["create_push"](script.client())

    assert str(error.value) == (
        "POST /codi/pn returned 400 (type=INVALID_PARAMETER, requestId=abc123-def456)"
    )
    assert (error.value.error_type, error.value.request_id) == (
        "INVALID_PARAMETER",
        "abc123-def456",
    )
    assert "5512345678" not in repr(error.value)
    assert "5512345678" not in repr(vars(error.value))


def test_error_fields_that_are_not_plain_tokens_are_dropped_before_they_can_be_logged() -> None:
    script = Script(
        json_response(
            400,
            {
                "error": {
                    "type": "INVALID\nINFO forged log line",
                    "requestId": {"nested": "object"},
                    "message": "x" * 5000,
                }
            },
        )
    )

    with pytest.raises(PeyRequestError) as error:
        POSTS["create_qr"](script.client())

    assert error.value.error_type is None
    assert error.value.request_id is None
    assert "forged" not in str(error.value)
    assert "xxxx" not in repr(vars(error.value))


def test_a_missing_request_id_is_tolerated() -> None:
    script = Script(pey_error(500, "INTERNAL_SERVER_ERROR", request_id=None))

    with pytest.raises(PeyServerError) as error:
        POSTS["create_qr"](script.client())

    assert error.value.request_id is None
    assert "requestId=unknown" in str(error.value)


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_a_redirect_is_never_followed(status: int) -> None:
    script = Script(httpx.Response(status, headers={"Location": "https://elsewhere.example/"}))

    with pytest.raises(PeyProtocolError, match=f"unexpected status {status}"):
        GETS["get_transaction"](script.client())

    assert len(script.requests) == 1


# --- A POST is sent exactly once -------------------------------------------------

POST_FAILURES: dict[str, tuple[httpx.Response | Exception, type[PeyError]]] = {
    "500": (pey_error(500, "INTERNAL_SERVER_ERROR"), PeyServerError),
    "502": (httpx.Response(502), PeyServerError),
    "503": (pey_error(503, "SERVICE_UNAVAILABLE"), PeyServerError),
    "504": (httpx.Response(504), PeyServerError),
    "429": (pey_error(429, "CALL_LIMIT_REACHED"), PeyRateLimitError),
    "429 with Retry-After": (
        pey_error(429, "CALL_LIMIT_REACHED", headers={"Retry-After": "1"}),
        PeyRateLimitError,
    ),
    "connection refused": (httpx.ConnectError("refused"), PeyTransportError),
    "connect timeout": (httpx.ConnectTimeout("slow"), PeyTransportError),
    "read timeout": (httpx.ReadTimeout("slow"), PeyTransportError),
    "connection dropped": (httpx.RemoteProtocolError("dropped"), PeyTransportError),
    "write failed": (httpx.WriteError("broken pipe"), PeyTransportError),
    "garbled response": (httpx.Response(200, content=b"not json"), PeyProtocolError),
}


@pytest.mark.parametrize("failure", POST_FAILURES)
@pytest.mark.parametrize("method", POSTS)
def test_a_post_is_never_retried(method: str, failure: str) -> None:
    step, expected = POST_FAILURES[failure]
    script = Script(step, json_response(201, {"id": "SECOND", "qrString": "second charge"}))

    with pytest.raises(expected):
        POSTS[method](script.client())

    assert len(script.requests) == 1
    assert script.sleeps == []


def test_the_real_transport_neither_retries_nor_reuses_connections() -> None:
    client = PeyClient(API_KEY)

    # Private attributes of httpx and httpcore: if an upgrade renames them, check by hand
    # that HTTPTransport(retries=0) and max_keepalive_connections=0 still hold, then update.
    pool = cast("Any", client)._http._transport._pool
    assert pool._retries == 0
    assert pool._max_keepalive_connections == 0
    assert cast("Any", client)._http.follow_redirects is False
    assert cast("Any", client)._http.trust_env is False
    client.close()


@pytest.mark.parametrize(
    ("failure", "request_sent"),
    [
        (httpx.ConnectError("refused"), False),
        (httpx.ConnectTimeout("slow"), False),
        (httpx.PoolTimeout("busy"), False),
        (httpx.ReadTimeout("slow"), True),
        (httpx.WriteTimeout("slow"), True),
        (httpx.WriteError("broken pipe"), True),
        (httpx.ReadError("reset"), True),
        (httpx.RemoteProtocolError("dropped"), True),
    ],
)
def test_a_transport_error_says_whether_pey_may_have_seen_the_request(
    failure: Exception, request_sent: bool
) -> None:
    script = Script(failure)

    with pytest.raises(PeyTransportError) as error:
        POSTS["create_qr"](script.client())

    assert error.value.request_sent is request_sent
    assert error.value.kind == type(failure).__name__
    assert error.value.operation == "POST /codi/qr"


# --- A GET is retried, within limits ---------------------------------------------

OK = json_response(200, {"id": "01TX", "status": "PAID", "amount": 1})


@pytest.mark.parametrize(
    "failure",
    [
        pey_error(500, "INTERNAL_SERVER_ERROR"),
        httpx.Response(502),
        pey_error(503, "SERVICE_UNAVAILABLE"),
        httpx.Response(504),
        pey_error(429, "CALL_LIMIT_REACHED"),
        httpx.ConnectError("refused"),
        httpx.ConnectTimeout("slow"),
        httpx.ReadTimeout("slow"),
        httpx.RemoteProtocolError("dropped"),
    ],
)
def test_a_get_is_retried_after_a_transient_failure(failure: httpx.Response | Exception) -> None:
    script = Script(failure, failure, OK)

    transaction = script.client().get_transaction("01TX")

    assert transaction.is_paid
    assert len(script.requests) == 3
    first, second = script.sleeps
    assert 0.15 <= first <= 0.3
    assert 0.3 <= second <= 0.6


@pytest.mark.parametrize("name", GETS)
def test_every_get_gives_up_after_three_attempts(name: str) -> None:
    script = Script(pey_error(503, "SERVICE_UNAVAILABLE"))

    with pytest.raises(PeyServerError):
        GETS[name](script.client())

    assert len(script.requests) == 3
    assert len(script.sleeps) == 2


def test_a_get_that_keeps_failing_to_connect_raises_the_transport_error() -> None:
    script = Script(httpx.ConnectError("refused"))

    with pytest.raises(PeyTransportError) as error:
        script.client().get_transaction("01TX")

    assert len(script.requests) == 3
    assert error.value.request_sent is False


@pytest.mark.parametrize(
    "response",
    [
        pey_error(400, "INVALID_REQUEST"),
        json_response(401, {"message": "Unauthorized"}),
        pey_error(403, "FORBIDDEN"),
        pey_error(404, "NOT_FOUND"),
        httpx.Response(200, content=b"not json"),
        httpx.Response(302, headers={"Location": "https://elsewhere.example/"}),
    ],
)
def test_a_get_is_not_retried_when_trying_again_cannot_help(response: httpx.Response) -> None:
    script = Script(response, OK)

    with pytest.raises(PeyError):
        script.client().get_transaction("01TX")

    assert len(script.requests) == 1
    assert script.sleeps == []


def test_retry_after_in_seconds_is_honoured() -> None:
    script = Script(pey_error(429, "CALL_LIMIT_REACHED", headers={"Retry-After": "2"}), OK)

    script.client().get_transaction("01TX")

    assert script.sleeps == [2.0]
    assert len(script.requests) == 2


def test_retry_after_as_a_date_is_honoured() -> None:
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=4), usegmt=True)
    script = Script(pey_error(429, "CALL_LIMIT_REACHED", headers={"Retry-After": when}), OK)

    script.client().get_transaction("01TX")

    assert len(script.sleeps) == 1
    assert 2.0 <= script.sleeps[0] <= 4.0


def test_retry_after_in_the_past_means_retry_now() -> None:
    when = format_datetime(datetime.now(UTC) - timedelta(hours=1), usegmt=True)
    script = Script(pey_error(429, "CALL_LIMIT_REACHED", headers={"Retry-After": when}), OK)

    script.client().get_transaction("01TX")

    assert script.sleeps == [0.0]


@pytest.mark.parametrize("value", ["soon", "-5", "1.5", ""])
def test_an_unreadable_retry_after_falls_back_to_backoff(value: str) -> None:
    script = Script(pey_error(429, "CALL_LIMIT_REACHED", headers={"Retry-After": value}), OK)

    script.client().get_transaction("01TX")

    assert len(script.sleeps) == 1
    assert 0.15 <= script.sleeps[0] <= 0.3


def test_a_retry_after_longer_than_the_budget_fails_at_once_and_reports_it() -> None:
    script = Script(pey_error(429, "CALL_LIMIT_REACHED", headers={"Retry-After": "60"}), OK)

    with pytest.raises(PeyRateLimitError) as error:
        script.client().get_transaction("01TX")

    assert error.value.retry_after == 60.0
    assert script.sleeps == []
    assert len(script.requests) == 1


def test_retries_share_one_fifteen_second_budget() -> None:
    script = Script(pey_error(503, "SERVICE_UNAVAILABLE"), seconds_per_request=7.0)

    with pytest.raises(PeyServerError):
        script.client().get_transaction("01TX")

    # 7 s + a short wait + 7 s leaves no room for a third attempt.
    assert len(script.requests) == 2
    assert script.requests[0].extensions["timeout"]["read"] == 15.0
    second = script.requests[1].extensions["timeout"]
    assert 7.6 <= second["read"] <= 7.9
    assert second["connect"] == 5.0


def test_a_slow_first_attempt_leaves_the_retry_only_what_is_left() -> None:
    script = Script(httpx.ReadTimeout("slow"), OK, seconds_per_request=12.0)

    script.client().get_transaction("01TX")

    timeout = script.requests[1].extensions["timeout"]
    assert timeout["read"] <= 3.0
    assert timeout["connect"] <= 3.0


def test_no_retry_is_started_when_the_budget_is_spent() -> None:
    script = Script(httpx.ReadTimeout("slow"), OK, seconds_per_request=15.0)

    with pytest.raises(PeyTransportError):
        script.client().get_transaction("01TX")

    assert len(script.requests) == 1
