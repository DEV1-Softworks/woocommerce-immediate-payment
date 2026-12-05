"""The charge endpoints, called through the local API as a signed store would.

Most of this file is about one promise: Pey is asked for an instrument at most once.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from cobro_inmediato.charges import (
    CREATION_TIMEOUT,
    INSTRUMENT_LIFETIME,
    MAX_INSTRUMENTS,
    METHOD_PUSH,
    METHOD_QR,
    STATUS_PAID,
    SWITCH_WINDOW,
    Charge,
    ChargeBook,
)
from cobro_inmediato.credentials import CredentialKind
from cobro_inmediato.handlers import charges as handler
from cobro_inmediato.store_auth import sign_request
from pey_client import FakePeyApi, FakePeyClient, PeyTransportError
from pey_client.fake import default_fake_api
from tests.support import PEY_API_KEY, SITE_URL, TABLE_NAME, Answer, Backend, ConnectedStore

PHONE = "5512345678"
KEY_HASH = "c0ffee" + "0" * 58
SUCCESS_URL = f"{SITE_URL}/checkout/order-received/1001/?key=wc_order_abc"
BACK_URL = f"{SITE_URL}/checkout/"


@dataclass
class Clock:
    now: datetime

    def __call__(self) -> datetime:
        return self.now

    def advance(self, by: timedelta) -> None:
        self.now += by


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock(datetime.now(UTC).replace(microsecond=0))
    monkeypatch.setattr(handler, "_now", clock)
    return clock


@pytest.fixture
def store(backend: Backend) -> ConnectedStore:
    return backend.connected_store()


@pytest.fixture
def pey() -> FakePeyApi:
    return default_fake_api()


@pytest.fixture
def book(backend: Backend) -> ChargeBook:
    return ChargeBook(table_name=TABLE_NAME, dynamodb=backend.dynamodb)


def order(method: str = METHOD_QR, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "order_id": "1001",
        "order_key_hash": KEY_HASH,
        "amount": "150.00",
        "concept": "Pedido 1001 de Café Ñandú",
        "method": method,
        **way(method),
        **overrides,
    }
    return {name: value for name, value in body.items() if value is not None}


def way(method: str, **overrides: Any) -> dict[str, Any]:
    """The fields that go with a method."""
    extra: dict[str, Any] = {
        "push": {"phone": PHONE},
        "link": {"success_url": SUCCESS_URL, "back_url": BACK_URL},
    }.get(method, {})
    return {**extra, **overrides}


def create(backend: Backend, store: ConnectedStore, method: str = METHOD_QR, **over: Any) -> Answer:
    return backend.request("POST", "/v1/charges", body=order(method, **over), signed_by=store)


def switch(
    backend: Backend, store: ConnectedStore, charge_id: str, method: str, **overrides: Any
) -> Answer:
    return backend.request(
        "POST",
        f"/v1/charges/{charge_id}/switch-method",
        body={"method": method, **way(method, **overrides)},
        signed_by=store,
    )


def show(backend: Backend, store: ConnectedStore, charge_id: str) -> Answer:
    return backend.request("GET", f"/v1/charges/{charge_id}", signed_by=store)


def posts(pey: FakePeyApi) -> list[str]:
    """The requests that create something at Pey. Each one is something a buyer can pay."""
    return [call for call in pey.calls if call.startswith("POST")]


def set_status(backend: Backend, charge_id: str, status: str) -> None:
    backend.dynamodb.update_item(
        TableName=TABLE_NAME,
        Key={"pk": {"S": f"CHARGE#{charge_id}"}, "sk": {"S": "CHARGE"}},
        UpdateExpression="SET #status = :status",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":status": {"S": status}},
    )


def stored(book: ChargeBook, charge_id: str) -> Charge:
    charge = book.get(charge_id)
    assert charge is not None
    return charge


# --- Creating -------------------------------------------------------------------------


def test_a_qr_charge_is_created(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock, book: ChargeBook
) -> None:
    answer = create(backend, store)

    assert answer.status == 201
    charge = answer.json
    assert charge == {
        "charge_id": charge["charge_id"],
        "order_id": "1001",
        "order_key_hash": KEY_HASH,
        "status": "pending",
        "amount": "150.00",
        "expires_at": (clock.now + INSTRUMENT_LIFETIME).isoformat(timespec="seconds"),
        "method": "qr",
        "payable_until": (clock.now + INSTRUMENT_LIFETIME).isoformat(timespec="seconds"),
        "qr_string": charge["qr_string"],
    }
    assert charge["qr_string"]
    assert answer.headers["cache-control"] == "no-store"
    assert posts(pey) == ["POST /codi/qr"]
    kept = stored(book, charge["charge_id"])
    assert (kept.store_id, kept.amount_centavos, kept.concept) == (
        store.store_id,
        15_000,
        "Pedido 1001 de Cafe Nandu",
    )


def test_pey_is_told_which_charge_the_instrument_belongs_to(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, book: ChargeBook
) -> None:
    charge = create(backend, store).json
    qr_id = stored(book, charge["charge_id"]).instruments[0].qr_id
    assert qr_id is not None

    payment = pey.pay_qr(qr_id)

    assert payment.amount == 150
    assert payment.reference == "1001"
    assert payment.concept == "Pedido 1001 de Cafe Nandu"
    with FakePeyClient(PEY_API_KEY) as client:
        metadata = client.get_transaction(payment.transaction_id).external_metadata
    assert metadata == {
        "charge_id": charge["charge_id"],
        "store_id": store.store_id,
        "order_id": "1001",
        "instrument": "1",
    }


def test_a_push_charge_is_created_and_the_phone_number_is_not_kept(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, caplog: pytest.LogCaptureFixture
) -> None:
    answer = create(backend, store, METHOD_PUSH)

    assert answer.status == 201
    assert answer.json["method"] == "push"
    assert answer.json["push_sent"] is True
    assert answer.json["phone_last4"] == "5678"
    assert "qr_string" not in answer.json
    assert posts(pey) == ["POST /codi/pn"]
    logged = caplog.text + "".join(repr(vars(record)) for record in caplog.records)
    for kept in (backend.everything_stored(), logged, answer.body.decode()):
        assert PHONE not in kept
        assert PHONE[:6] not in kept


def test_a_link_charge_is_created(backend: Backend, store: ConnectedStore, pey: FakePeyApi) -> None:
    answer = create(backend, store, "link")

    assert answer.status == 201
    assert answer.json["method"] == "link"
    assert answer.json["payment_link_url"].startswith("https://")
    assert posts(pey) == ["POST /payment-link/create"]


def test_an_order_id_that_is_not_a_number_gets_a_neutral_reference(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, book: ChargeBook
) -> None:
    charge = create(backend, store, order_id="wc-ABC_1").json
    qr_id = stored(book, charge["charge_id"]).instruments[0].qr_id
    assert qr_id is not None

    assert pey.pay_qr(qr_id).reference == "0"


# --- Asking twice ---------------------------------------------------------------------


@pytest.mark.parametrize("method", ["qr", "push", "link"])
def test_asking_again_returns_the_same_charge_and_does_not_call_pey(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, method: str
) -> None:
    first = create(backend, store, method)
    again = [create(backend, store, method) for _ in range(3)]

    assert first.status == 201
    assert [answer.status for answer in again] == [200, 200, 200]
    assert all(answer.json == first.json for answer in again)
    assert len(posts(pey)) == 1
    assert len(backend.items(f"ORDER#{store.store_id}#1001")) == 1


def test_asking_again_with_another_method_does_not_create_a_second_instrument(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    first = create(backend, store, METHOD_QR)
    again = create(backend, store, METHOD_PUSH)

    assert again.status == 200
    assert again.json == first.json
    assert posts(pey) == ["POST /codi/qr"]


@pytest.mark.parametrize("change", [{"amount": "150.01"}, {"order_key_hash": "f" * 64}])
def test_the_same_order_with_another_amount_or_key_is_a_conflict(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, change: dict[str, str]
) -> None:
    create(backend, store)
    answer = create(backend, store, **change)

    assert (answer.status, answer.error_code) == (409, "order_conflict")
    assert len(posts(pey)) == 1


def test_two_stores_can_have_an_order_with_the_same_number(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    other = backend.connected_store()

    mine, theirs = create(backend, store), create(backend, other)

    assert (mine.status, theirs.status) == (201, 201)
    assert mine.json["charge_id"] != theirs.json["charge_id"]
    assert len(posts(pey)) == 2


def test_a_request_that_arrives_while_the_first_is_at_pey_waits_and_does_not_call_pey(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock, book: ChargeBook
) -> None:
    """The first request claimed the order and has not heard from Pey yet."""
    in_flight = Charge.start(
        store_id=store.store_id,
        order_id="1001",
        order_key_hash=KEY_HASH,
        amount_centavos=15_000,
        concept="Pedido 1001",
        method=METHOD_QR,
        phone_last4=None,
        now=clock.now,
    )
    book.open(in_flight)

    answer = create(backend, store)

    assert (answer.status, answer.error_code) == (409, "charge_in_progress")
    assert answer.headers["retry-after"] == "2"
    assert posts(pey) == []
    assert show(backend, store, in_flight.charge_id).json["method"] is None


def test_the_loser_of_a_race_for_the_order_does_not_call_pey(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both requests read "no charge yet". Only one of them gets to write the claim."""
    winner = create(backend, store).json
    real_for_order = ChargeBook.for_order
    reads = []

    def blind_first_read(self: ChargeBook, store_id: str, order_id: str) -> Charge | None:
        reads.append(order_id)
        return None if len(reads) == 1 else real_for_order(self, store_id, order_id)

    monkeypatch.setattr(ChargeBook, "for_order", blind_first_read)

    loser = create(backend, store)

    assert loser.status == 200
    assert loser.json == winner
    assert len(posts(pey)) == 1
    assert len(reads) == 2


# --- When Pey does not create the instrument ------------------------------------------


@pytest.mark.parametrize(
    ("status", "error_type", "failure"),
    [
        (500, "INTERNAL_ERROR", "pey_outcome_unknown"),
        (503, "SERVICE_UNAVAILABLE", "pey_outcome_unknown"),
        (429, "CALL_LIMIT_REACHED", "pey_rate_limited"),
        (400, "INVALID_REQUEST", "pey_rejected"),
        (400, "AUTH_ERROR", "pey_key_rejected"),
        (401, "UNAUTHORIZED", "pey_key_rejected"),
    ],
)
def test_a_failed_creation_is_recorded_and_never_sent_again(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    status: int,
    error_type: str,
    failure: str,
) -> None:
    pey.fail_next(status, error_type)

    first = create(backend, store)
    again = create(backend, store)

    assert first.status == 201
    assert first.json["status"] == "failed"
    assert first.json["method"] is None
    assert first.json["failure"] == {"method": "qr", "code": failure}
    assert "qr_string" not in first.json
    assert (again.status, again.json) == (200, first.json)
    # One POST, whatever became of it. Asking again for the order is not a retry.
    assert posts(pey) == ["POST /codi/qr"]


@pytest.mark.parametrize(
    ("request_sent", "failure"), [(True, "pey_outcome_unknown"), (False, "pey_unreachable")]
)
def test_a_timeout_is_recorded_by_whether_pey_may_have_acted(
    backend: Backend,
    store: ConnectedStore,
    monkeypatch: pytest.MonkeyPatch,
    request_sent: bool,
    failure: str,
) -> None:
    attempts = []

    def time_out(*_: Any) -> dict[str, str]:
        attempts.append(1)
        raise PeyTransportError("POST /codi/qr", kind="timeout", request_sent=request_sent)

    monkeypatch.setattr(handler, "_create", time_out)

    first = create(backend, store)
    create(backend, store)

    assert first.json["failure"] == {"method": "qr", "code": failure}
    assert len(attempts) == 1


def test_an_instrument_left_half_created_is_written_off_and_never_sent(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock, book: ChargeBook
) -> None:
    """The invocation that claimed the order died before recording what Pey said."""
    orphan = Charge.start(
        store_id=store.store_id,
        order_id="1001",
        order_key_hash=KEY_HASH,
        amount_centavos=15_000,
        concept="Pedido 1001",
        method=METHOD_PUSH,
        phone_last4="5678",
        now=clock.now,
    )
    book.open(orphan)
    clock.advance(CREATION_TIMEOUT)

    answer = create(backend, store, METHOD_PUSH)

    assert answer.status == 200
    assert answer.json["status"] == "failed"
    assert answer.json["failure"] == {"method": "push", "code": "abandoned"}
    assert posts(pey) == []
    assert stored(book, orphan.charge_id).latest.failure == "abandoned"
    assert show(backend, store, orphan.charge_id).json == answer.json


def test_a_store_whose_key_is_gone_creates_nothing(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    backend.vault.delete(store.store_id, CredentialKind.PEY_API_KEY)

    answer = create(backend, store)

    assert (answer.status, answer.error_code) == (409, "store_must_reconnect")
    assert posts(pey) == []
    assert backend.items(f"ORDER#{store.store_id}#1001") == []


# --- What is not a charge request -----------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"order_id": 1001},
        {"order_id": ""},
        {"order_id": "10 01"},
        {"order_id": "x" * 65},
        {"order_key_hash": "abc"},
        {"order_key_hash": "G" * 64},
        {"amount": 150},
        {"amount": 150.0},
        {"amount": "150"},
        {"amount": "150.5"},
        {"amount": "150.000"},
        {"amount": "-1.00"},
        {"amount": "0.00"},
        {"amount": "1000000.01"},
        {"amount": "1e3"},
        {"concept": ""},
        {"concept": "   "},
        {"concept": "ñ" * 201},
        {"concept": 7},
        {"method": "card"},
        {"method": None},
        {"phone": PHONE},
        {"success_url": SUCCESS_URL, "back_url": BACK_URL},
        {"expires_in": 3600},
        {"attempt": 2},
    ],
)
def test_a_malformed_request_is_refused_before_anything_happens(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, change: dict[str, Any]
) -> None:
    answer = create(backend, store, **change)

    assert (answer.status, answer.error_code) == (400, "invalid_request")
    assert posts(pey) == []
    assert "ORDER#" not in backend.everything_stored()
    assert "CHARGE#" not in backend.everything_stored()


@pytest.mark.parametrize(
    "phone", ["", "551234567", "55123456789", "55-1234-5678", "+525512345678", 5512345678, None]
)
def test_a_push_needs_ten_digits(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, phone: object
) -> None:
    answer = create(backend, store, METHOD_PUSH, phone=phone)

    assert (answer.status, answer.error_code) == (400, "invalid_request")
    assert posts(pey) == []


@pytest.mark.parametrize(
    "urls",
    [
        {"success_url": "http://tienda.example/gracias"},
        {"success_url": "https://evil.example/gracias"},
        {"back_url": "https://tienda.example.evil.example/"},
        {"back_url": "https://user:pass@tienda.example/"},
        {"back_url": "https://tienda.example:8443/"},
        {"success_url": "javascript:alert(1)"},
        {"success_url": "https://tienda.example/a b"},
        {"success_url": None},
        {"back_url": 7},
    ],
)
def test_a_link_only_returns_to_the_store_itself(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, urls: dict[str, Any]
) -> None:
    answer = create(backend, store, "link", **urls)

    assert (answer.status, answer.error_code) == (400, "invalid_request")
    assert posts(pey) == []


def test_an_unsigned_or_tampered_request_never_reaches_a_charge(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    unsigned = backend.request("POST", "/v1/charges", body=order())
    signed_for_another_body = backend.request(
        "POST",
        "/v1/charges",
        body=order(amount="1.00"),
        headers=_headers_for(store, order(amount="150.00")),
    )

    assert unsigned.status == 401
    assert (signed_for_another_body.status, signed_for_another_body.error_code) == (
        401,
        "body_not_signed",
    )
    assert posts(pey) == []
    assert "CHARGE#" not in backend.everything_stored()


def _headers_for(store: ConnectedStore, body: dict[str, Any]) -> dict[str, str]:
    return sign_request(
        store.store_secret,
        store_id=store.store_id,
        method="POST",
        path="/v1/charges",
        body=json.dumps(body).encode(),
    )


# --- Reading --------------------------------------------------------------------------


def test_a_store_reads_its_charge(backend: Backend, store: ConnectedStore) -> None:
    created = create(backend, store).json

    answer = show(backend, store, created["charge_id"])

    assert (answer.status, answer.json) == (200, created)


def test_another_stores_charge_does_not_exist(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    other = backend.connected_store()
    charge_id = create(backend, store).json["charge_id"]

    reading = show(backend, other, charge_id)
    switching = switch(backend, other, charge_id, METHOD_PUSH)
    missing = show(backend, store, "ch_" + "0" * 32)
    malformed = show(backend, store, "not-a-charge")

    for answer in (reading, switching, missing, malformed):
        assert (answer.status, answer.error_code) == (404, "charge_not_found")
    assert reading.body == missing.body
    assert posts(pey) == ["POST /codi/qr"]


def test_what_can_be_paid_with_is_shown_only_while_it_can(
    backend: Backend, store: ConnectedStore, clock: Clock
) -> None:
    charge_id = create(backend, store).json["charge_id"]

    clock.advance(INSTRUMENT_LIFETIME)
    late = show(backend, store, charge_id).json
    set_status(backend, charge_id, STATUS_PAID)
    clock.advance(-INSTRUMENT_LIFETIME)
    paid = show(backend, store, charge_id).json

    # Still pending until the sweeper has asked Pey; but there is nothing left to scan.
    assert (late["status"], late["method"]) == ("pending", "qr")
    assert "qr_string" not in late
    assert "payable_until" not in late
    assert (paid["status"], paid["method"]) == ("paid", "qr")
    assert "qr_string" not in paid
    assert "payable_until" not in paid


# --- Switching method -----------------------------------------------------------------


def test_switching_adds_an_instrument_to_the_same_charge(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock, book: ChargeBook
) -> None:
    created = create(backend, store).json
    clock.advance(timedelta(minutes=2))

    answer = switch(backend, store, created["charge_id"], METHOD_PUSH)

    assert answer.status == 200
    switched = answer.json
    assert switched["charge_id"] == created["charge_id"]
    assert (switched["status"], switched["method"]) == ("pending", "push")
    assert (switched["push_sent"], switched["phone_last4"]) == (True, "5678")
    assert switched["expires_at"] == (clock.now + INSTRUMENT_LIFETIME).isoformat(timespec="seconds")
    assert posts(pey) == ["POST /codi/qr", "POST /codi/pn"]
    assert [i.method for i in stored(book, created["charge_id"]).instruments] == ["qr", "push"]


def test_switching_back_reuses_what_the_buyer_already_has(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock
) -> None:
    created = create(backend, store).json
    switch(backend, store, created["charge_id"], METHOD_PUSH)
    clock.advance(timedelta(minutes=1))

    back = switch(backend, store, created["charge_id"], METHOD_QR)
    again = switch(backend, store, created["charge_id"], METHOD_PUSH)

    assert (back.status, back.json["method"]) == (200, "qr")
    assert back.json["qr_string"] == created["qr_string"]
    assert (again.status, again.json["method"]) == (200, "push")
    # Two instruments exist at Pey, however often the buyer goes back and forth.
    assert posts(pey) == ["POST /codi/qr", "POST /codi/pn"]


def test_a_reused_instrument_says_when_it_runs_out_which_can_be_before_the_charge_does(
    backend: Backend, store: ConnectedStore, clock: Clock
) -> None:
    created = create(backend, store).json
    clock.advance(timedelta(minutes=2))
    pushed = switch(backend, store, created["charge_id"], METHOD_PUSH).json

    back = switch(backend, store, created["charge_id"], METHOD_QR).json

    # The charge stays open as long as the push can be accepted; the QR on screen does not.
    assert back["qr_string"] == created["qr_string"]
    assert back["payable_until"] == created["expires_at"]
    assert back["expires_at"] == pushed["expires_at"] == pushed["payable_until"]
    assert back["payable_until"] < back["expires_at"]


def test_a_qr_about_to_expire_is_replaced_by_a_new_one(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock
) -> None:
    created = create(backend, store).json
    switch(backend, store, created["charge_id"], METHOD_PUSH)
    clock.advance(INSTRUMENT_LIFETIME - timedelta(seconds=30))

    back = switch(backend, store, created["charge_id"], METHOD_QR)

    assert back.json["qr_string"] != created["qr_string"]
    assert posts(pey) == ["POST /codi/qr", "POST /codi/pn", "POST /codi/qr"]


def test_a_second_push_to_the_same_phone_reuses_the_first(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    created = create(backend, store, METHOD_PUSH).json

    again = switch(backend, store, created["charge_id"], METHOD_PUSH)

    assert (again.status, again.json["push_sent"]) == (200, True)
    assert posts(pey) == ["POST /codi/pn"]


def test_a_push_to_another_phone_waits_until_the_first_cannot_be_accepted(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock
) -> None:
    created = create(backend, store, METHOD_PUSH).json
    clock.advance(timedelta(minutes=2))
    # A QR made now outlives the push, and keeps the charge open after it.
    switch(backend, store, created["charge_id"], METHOD_QR)
    clock.advance(timedelta(minutes=1))

    refused = switch(backend, store, created["charge_id"], METHOD_PUSH, phone="5587654321")
    clock.advance(timedelta(minutes=3))
    allowed = switch(backend, store, created["charge_id"], METHOD_PUSH, phone="5587654321")

    assert (refused.status, refused.error_code) == (409, "push_pending")
    assert refused.headers["retry-after"] == "180"
    assert (allowed.status, allowed.json["phone_last4"]) == (200, "4321")
    assert posts(pey) == ["POST /codi/pn", "POST /codi/qr", "POST /codi/pn"]


def test_no_second_push_after_one_whose_outcome_is_unknown(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock
) -> None:
    """Pey may have sent it. A second request on the same phone could be a second payment."""
    pey.fail_next(500, "INTERNAL_ERROR")
    created = create(backend, store, METHOD_PUSH).json
    assert created["status"] == "failed"

    push = switch(backend, store, created["charge_id"], METHOD_PUSH)
    qr = switch(backend, store, created["charge_id"], METHOD_QR)

    assert (push.status, push.error_code) == (409, "push_pending")
    assert int(push.headers["retry-after"]) == int(
        (CREATION_TIMEOUT + INSTRUMENT_LIFETIME).total_seconds()
    )
    # Another method is still open to the buyer, and it rescues the charge.
    assert (qr.status, qr.json["status"], qr.json["method"]) == (200, "pending", "qr")
    assert posts(pey) == ["POST /codi/pn", "POST /codi/qr"]


def test_a_link_is_never_created_twice(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock
) -> None:
    created = create(backend, store, "link").json
    clock.advance(INSTRUMENT_LIFETIME - timedelta(seconds=10))
    switch(backend, store, created["charge_id"], METHOD_QR)
    clock.advance(timedelta(minutes=3))

    back = switch(backend, store, created["charge_id"], "link")

    assert back.status == 200
    assert back.json["payment_link_url"] == created["payment_link_url"]
    assert back.json["expires_at"] == (clock.now + INSTRUMENT_LIFETIME).isoformat(
        timespec="seconds"
    )
    assert posts(pey) == ["POST /payment-link/create", "POST /codi/qr"]


def test_switching_is_how_a_failed_charge_is_tried_again(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    pey.fail_next(429, "CALL_LIMIT_REACHED")
    failed = create(backend, store).json

    retried = switch(backend, store, failed["charge_id"], METHOD_QR)

    assert failed["status"] == "failed"
    assert (retried.status, retried.json["status"], retried.json["method"]) == (
        200,
        "pending",
        "qr",
    )
    assert retried.json["qr_string"]
    assert "failure" not in retried.json
    assert posts(pey) == ["POST /codi/qr", "POST /codi/qr"]


def test_a_switch_that_fails_leaves_the_buyer_what_they_had(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    created = create(backend, store).json
    pey.fail_next(400, "INVALID_REQUEST")

    answer = switch(backend, store, created["charge_id"], METHOD_PUSH)

    assert answer.status == 200
    assert (answer.json["status"], answer.json["method"]) == ("pending", "qr")
    assert answer.json["qr_string"] == created["qr_string"]
    assert answer.json["failure"] == {"method": "push", "code": "pey_rejected"}


def test_a_charge_has_a_limited_number_of_instruments(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    for _ in range(MAX_INSTRUMENTS):
        pey.fail_next(429, "CALL_LIMIT_REACHED")
    charge_id = create(backend, store).json["charge_id"]
    for _ in range(MAX_INSTRUMENTS - 1):
        assert switch(backend, store, charge_id, METHOD_QR).json["status"] == "failed"

    answer = switch(backend, store, charge_id, METHOD_QR)

    assert (answer.status, answer.error_code) == (409, "too_many_attempts")
    assert len(posts(pey)) == MAX_INSTRUMENTS


@pytest.mark.parametrize(
    "close",
    [
        lambda backend, clock, charge_id: clock.advance(INSTRUMENT_LIFETIME),
        lambda backend, clock, charge_id: set_status(backend, charge_id, "paid"),
        lambda backend, clock, charge_id: set_status(backend, charge_id, "expired"),
        lambda backend, clock, charge_id: set_status(backend, charge_id, "amount_mismatch"),
    ],
    ids=["past its expiry", "paid", "expired", "amount mismatch"],
)
def test_a_closed_charge_takes_no_new_method(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    clock: Clock,
    close: Callable[[Backend, Clock, str], None],
) -> None:
    charge_id = create(backend, store).json["charge_id"]
    close(backend, clock, charge_id)

    answer = switch(backend, store, charge_id, METHOD_PUSH)

    assert (answer.status, answer.error_code) == (409, "charge_closed")
    assert posts(pey) == ["POST /codi/qr"]


def test_a_charge_cannot_be_kept_open_by_switching_forever(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock
) -> None:
    charge_id = create(backend, store, "link").json["charge_id"]
    step = INSTRUMENT_LIFETIME - timedelta(seconds=30)
    answers = []
    for _ in range(10):
        clock.advance(step)
        answers.append(switch(backend, store, charge_id, "link"))

    statuses = [answer.status for answer in answers]
    closed_from = statuses.index(409)
    assert all(status == 200 for status in statuses[:closed_from])
    assert all(status == 409 for status in statuses[closed_from:])
    assert step * closed_from < SWITCH_WINDOW + step
    assert posts(pey) == ["POST /payment-link/create"]


def test_two_switches_from_the_same_read_create_one_instrument(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another request recorded its intention between this one's read and its write."""
    charge_id = create(backend, store).json["charge_id"]
    real_save = ChargeBook.save
    saves: list[int] = []

    def overtaken(self: ChargeBook, read: Charge, changed: Charge) -> Charge:
        if not saves:
            saves.append(1)
            real_save(self, read, read.adding("link", phone_last4=None, now=handler._now()))
        return real_save(self, read, changed)

    monkeypatch.setattr(ChargeBook, "save", overtaken)

    answer = switch(backend, store, charge_id, METHOD_PUSH)

    assert (answer.status, answer.error_code) == (409, "charge_changed")
    # This request never got to call Pey; the push was not sent.
    assert posts(pey) == ["POST /codi/qr"]
    assert [i.method for i in stored(book, charge_id).instruments] == ["qr", "link"]


def test_a_switch_while_an_instrument_is_being_created_waits(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock, book: ChargeBook
) -> None:
    charge_id = create(backend, store).json["charge_id"]
    charge = stored(book, charge_id)
    book.save(charge, charge.adding(METHOD_PUSH, phone_last4="5678", now=clock.now))

    answer = switch(backend, store, charge_id, "link")

    assert (answer.status, answer.error_code) == (409, "charge_in_progress")
    assert posts(pey) == ["POST /codi/qr"]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"method": "card"},
        {"method": "push"},
        {"method": "qr", "phone": PHONE},
        {"method": "link", "success_url": SUCCESS_URL},
        {"method": "qr", "amount": "1.00"},
    ],
)
def test_a_malformed_switch_is_refused(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, body: dict[str, Any]
) -> None:
    charge_id = create(backend, store).json["charge_id"]

    answer = backend.request(
        "POST", f"/v1/charges/{charge_id}/switch-method", body=body, signed_by=store
    )

    assert (answer.status, answer.error_code) == (400, "invalid_request")
    assert posts(pey) == ["POST /codi/qr"]


# --- What the logs hold ---------------------------------------------------------------


def test_the_api_key_and_the_qr_never_reach_the_logs(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, caplog: pytest.LogCaptureFixture
) -> None:
    created = create(backend, store).json
    pey.fail_next(500, "INTERNAL_ERROR")
    switch(backend, store, created["charge_id"], METHOD_PUSH)

    logged = caplog.text + "".join(repr(vars(record)) for record in caplog.records)
    assert "instrument created" in logged
    assert "instrument not created" in logged
    assert PEY_API_KEY not in logged
    assert created["qr_string"] not in logged
    assert PHONE not in logged
    assert KEY_HASH not in logged
