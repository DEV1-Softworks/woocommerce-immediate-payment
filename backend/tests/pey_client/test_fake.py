"""The fake Pey behaves like the documented one, including the parts that hurt."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from pey_client import (
    PAYABLE_CODI_PUSH,
    PAYABLE_CODI_QR,
    PAYABLE_PAYMENT_LINK,
    FakePaymentError,
    FakePeyApi,
    FakePeyClient,
    PeyAuthError,
    PeyForbiddenError,
    PeyNotFoundError,
    PeyRateLimitError,
    PeyRequestError,
    PeyServerError,
)
from pey_client.fake import PAGE_SIZE, STATE_FILE_VARIABLE, default_fake_api

START = datetime(2026, 12, 3, 18, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def api(clock: Clock) -> FakePeyApi:
    return FakePeyApi(now=clock)


@pytest.fixture
def client(api: FakePeyApi) -> Iterator[FakePeyClient]:
    with FakePeyClient("store-a-key", api=api, sleep=lambda _: None) as client:
        yield client


@pytest.fixture
def other_store(api: FakePeyApi) -> Iterator[FakePeyClient]:
    with FakePeyClient("store-b-key", api=api, sleep=lambda _: None) as client:
        yield client


def create_qr(client: FakePeyClient, amount: str = "150.50") -> str:
    return client.create_qr(
        amount=Decimal(amount),
        concept="Pedido 1001",
        expiration_seconds=600,
        reference="1001",
        metadata={"charge_id": "chg_1"},
    ).id


def test_a_qr_is_paid_and_the_transaction_points_back_to_it(
    api: FakePeyApi, client: FakePeyClient
) -> None:
    qr_id = create_qr(client)
    assert client.list_qr_transactions(qr_id).items == ()

    payment = api.pay_qr(qr_id)

    transaction = client.get_transaction(payment.transaction_id)
    assert transaction.is_paid
    assert transaction.amount == transaction.base_amount == Decimal("150.50")
    assert (transaction.payable_type, transaction.payable_id) == (PAYABLE_CODI_QR, qr_id)
    assert transaction.external_metadata == {"charge_id": "chg_1"}
    assert transaction.date_paid == START
    assert transaction.tracking_key is not None
    assert [item.id for item in client.list_qr_transactions(qr_id).items] == [transaction.id]
    # What a webhook about this payment would carry.
    assert payment.payable_type == PAYABLE_CODI_QR
    assert (payment.payable_id, payment.amount) == (qr_id, Decimal("150.50"))
    assert (payment.concept, payment.reference) == ("Pedido 1001", "1001")
    assert payment.metadata == {"charge_id": "chg_1"}
    assert payment.date_paid == START


def test_the_fake_qr_cannot_be_mistaken_for_a_real_one(client: FakePeyClient) -> None:
    qr = client.create_qr(amount=Decimal("1.00"), concept="Pedido 1", expiration_seconds=600)

    assert f'"IDC":"{qr.id}"' in qr.qr_string
    assert '"fake":true' in qr.qr_string


def test_a_qr_can_be_paid_twice_like_the_real_one(api: FakePeyApi, client: FakePeyClient) -> None:
    qr_id = create_qr(client)

    first = api.pay_qr(qr_id)
    second = api.pay_qr(qr_id)

    assert first.transaction_id != second.transaction_id
    assert len(client.list_qr_transactions(qr_id).items) == 2


def test_an_expired_qr_cannot_be_paid(api: FakePeyApi, client: FakePeyClient, clock: Clock) -> None:
    qr_id = create_qr(client)

    clock.advance(599)
    api.pay_qr(qr_id)
    clock.advance(1)
    with pytest.raises(FakePaymentError, match="expired"):
        api.pay_qr(qr_id)


def test_a_qr_payment_can_be_for_another_amount(api: FakePeyApi, client: FakePeyClient) -> None:
    qr_id = create_qr(client, "150.50")

    payment = api.pay_qr(qr_id, amount=Decimal("15.05"))

    assert client.get_transaction(payment.transaction_id).base_amount == Decimal("15.05")


def test_a_push_stays_pending_until_the_payer_accepts(
    api: FakePeyApi, client: FakePeyClient, clock: Clock
) -> None:
    push = client.create_push(
        amount=Decimal("50.00"),
        phone_number="5512345678",
        concept="Pedido 1002",
        expiration_seconds=360,
        metadata={"charge_id": "chg_2"},
    )
    assert push.codi_id is not None
    assert len(push.codi_id) == 20
    pending = client.get_transaction(push.transaction_id)
    assert not pending.is_paid
    assert pending.payable_type == PAYABLE_CODI_PUSH
    assert pending.date_paid is None

    clock.advance(30)
    payment = api.pay_push(push.transaction_id)

    paid = client.get_transaction(push.transaction_id)
    assert payment.transaction_id == push.transaction_id
    assert paid.is_paid
    assert paid.base_amount == Decimal("50.00")
    assert paid.date_paid == START + timedelta(seconds=30)
    assert paid.external_metadata == {"charge_id": "chg_2"}
    with pytest.raises(FakePaymentError, match="already paid"):
        api.pay_push(push.transaction_id)


def test_an_expired_push_cannot_be_paid(
    api: FakePeyApi, client: FakePeyClient, clock: Clock
) -> None:
    push = client.create_push(
        amount=Decimal("50.00"),
        phone_number="5512345678",
        concept="Pedido 1002",
        expiration_seconds=360,
    )

    clock.advance(360)

    with pytest.raises(FakePaymentError, match="expired"):
        api.pay_push(push.transaction_id)
    assert not client.get_transaction(push.transaction_id).is_paid


def test_a_link_paid_by_card_adds_the_fee_on_top_of_the_base(
    api: FakePeyApi, client: FakePeyClient
) -> None:
    link = client.create_payment_link(
        amount=Decimal("500.00"),
        success_url="https://tienda.example/gracias",
        back_url="https://tienda.example/pago",
        client_reference_id="chg_3",
        metadata={"charge_id": "chg_3"},
    )
    assert link.url == f"https://app.pey.mx/payment-link/{link.id}"
    before = client.get_payment_link(link.id)
    assert (before.status, before.remaining_amount) == ("PENDING", Decimal("500.00"))
    assert before.payments == ()

    payment = api.pay_link(link.id, payment_method="CARD", fee=Decimal("17.50"))

    transaction = client.get_transaction(payment.transaction_id)
    assert transaction.is_paid
    assert transaction.amount == Decimal("517.50")
    assert transaction.base_amount == Decimal("500.00")
    assert transaction.payment_method == "CARD"
    assert (transaction.payable_type, transaction.payable_id) == (PAYABLE_PAYMENT_LINK, link.id)
    after = client.get_payment_link(link.id)
    assert (after.status, after.remaining_amount) == ("PAID", Decimal(0))
    assert after.client_reference_id == "chg_3"
    assert after.metadata == {"charge_id": "chg_3"}
    assert [paid.transaction_id for paid in after.payments] == [payment.transaction_id]
    with pytest.raises(FakePaymentError, match="already paid"):
        api.pay_link(link.id)


def test_the_payer_cannot_pay_what_does_not_exist(api: FakePeyApi) -> None:
    with pytest.raises(FakePaymentError, match="no such QR"):
        api.pay_qr("MISSING")
    with pytest.raises(FakePaymentError, match="no such push"):
        api.pay_push("MISSING")
    with pytest.raises(FakePaymentError, match="no such payment link"):
        api.pay_link("MISSING")


def test_one_store_cannot_see_the_resources_of_another(
    api: FakePeyApi, client: FakePeyClient, other_store: FakePeyClient
) -> None:
    qr_id = create_qr(client)
    payment = api.pay_qr(qr_id)
    link = client.create_payment_link(
        amount=Decimal("1.00"),
        success_url="https://tienda.example/gracias",
        back_url="https://tienda.example/pago",
    )

    with pytest.raises(PeyNotFoundError):
        other_store.get_transaction(payment.transaction_id)
    with pytest.raises(PeyNotFoundError):
        other_store.list_qr_transactions(qr_id)
    with pytest.raises(PeyForbiddenError):
        other_store.get_payment_link(link.id)
    assert payment.api_key_id != api.pay_qr(create_qr(other_store)).api_key_id


def test_unknown_resources_are_not_found(client: FakePeyClient) -> None:
    with pytest.raises(PeyNotFoundError):
        client.get_transaction("01MISSING")
    with pytest.raises(PeyNotFoundError):
        client.list_qr_transactions("MISSING")
    with pytest.raises(PeyNotFoundError):
        client.get_payment_link("01MISSING")


def test_a_key_with_the_invalid_prefix_is_rejected(api: FakePeyApi) -> None:
    with FakePeyClient("invalid-anything", api=api) as rejected:
        with pytest.raises(PeyAuthError):
            rejected.validate_api_key()
        with pytest.raises(PeyAuthError):
            create_qr(rejected)


def test_a_key_without_codi_validates_but_cannot_charge(api: FakePeyApi) -> None:
    with FakePeyClient("nocodi-anything", api=api) as no_codi:
        no_codi.validate_api_key()

        with pytest.raises(PeyRequestError) as error:
            create_qr(no_codi)
        assert error.value.error_type == "INVALID_STATE"
        with pytest.raises(PeyRequestError):
            no_codi.create_push(
                amount=Decimal("1.00"),
                phone_number="5512345678",
                concept="Pedido 1",
                expiration_seconds=360,
            )


def test_an_injected_failure_hits_one_request(api: FakePeyApi, client: FakePeyClient) -> None:
    api.fail_next(503, "SERVICE_UNAVAILABLE")

    with pytest.raises(PeyServerError):
        create_qr(client)

    assert api.calls == ["POST /codi/qr"]
    create_qr(client)


def test_a_get_rides_out_an_injected_failure(api: FakePeyApi, client: FakePeyClient) -> None:
    payment = api.pay_qr(create_qr(client))
    api.calls.clear()
    api.fail_next(429, "CALL_LIMIT_REACHED", retry_after=1)

    assert client.get_transaction(payment.transaction_id).is_paid
    assert len(api.calls) == 2


def test_an_injected_rate_limit_reports_its_retry_after(
    api: FakePeyApi, client: FakePeyClient
) -> None:
    api.fail_next(429, "CALL_LIMIT_REACHED", retry_after=30)

    with pytest.raises(PeyRateLimitError) as error:
        create_qr(client)

    assert error.value.retry_after == 30.0


def test_listings_come_in_pages_of_eighty_newest_first(
    api: FakePeyApi, client: FakePeyClient, clock: Clock
) -> None:
    qr_id = create_qr(client)
    paid = []
    for _ in range(PAGE_SIZE + 5):
        clock.advance(1)
        paid.append(api.pay_qr(qr_id).transaction_id)

    first = client.list_qr_transactions(qr_id)
    assert len(first.items) == PAGE_SIZE
    assert first.items[0].id == paid[-1]
    assert first.next_token is not None
    second = client.list_qr_transactions(qr_id, next_token=first.next_token)
    assert len(second.items) == 5
    assert second.next_token is None
    assert [item.id for item in (*first.items, *second.items)] == paid[::-1]
    with pytest.raises(PeyRequestError) as error:
        client.list_qr_transactions(qr_id, next_token="garbage")
    assert error.value.error_type == "INVALID_PARAMETERS"


def test_calls_are_recorded_so_tests_can_prove_none_was_made(
    api: FakePeyApi, client: FakePeyClient
) -> None:
    qr_id = create_qr(client)
    client.list_qr_transactions(qr_id)

    assert api.calls == ["POST /codi/qr", f"GET /transaction/codi/qr/{qr_id}"]


def test_reset_forgets_everything(api: FakePeyApi, client: FakePeyClient) -> None:
    qr_id = create_qr(client)
    api.fail_next(500, "INTERNAL_SERVER_ERROR")

    api.reset()

    assert api.calls == []
    with pytest.raises(PeyNotFoundError):
        client.list_qr_transactions(qr_id)


def test_clients_built_without_an_api_share_the_process_wide_fake() -> None:
    shared = default_fake_api()
    shared.reset()
    try:
        with FakePeyClient("store-a-key") as first, FakePeyClient("store-a-key") as second:
            qr = first.create_qr(amount=Decimal("1.00"), concept="Pedido 1", expiration_seconds=600)
            payment = shared.pay_qr(qr.id)

            assert second.get_transaction(payment.transaction_id).is_paid
    finally:
        shared.reset()


# --- The webhook Pey would send ------------------------------------------------


def test_a_qr_payment_knows_the_webhook_pey_would_send(
    api: FakePeyApi, client: FakePeyClient
) -> None:
    qr = client.create_qr(
        amount=Decimal("150.50"),
        concept="Pedido 1001",
        expiration_seconds=600,
        reference="1001",
        metadata={"charge_id": "ch_1"},
    )
    payment = api.pay_qr(qr.id)

    event = payment.webhook_event()

    assert event == {
        "type": "codi.qr.payment_received",
        "amount": Decimal("150.50"),
        "apiKeyId": payment.api_key_id,
        "codiQrId": qr.id,
        "concept": "Pedido 1001",
        "datePaid": int(START.timestamp()),
        "numRef": "1001",
        "transactionId": payment.transaction_id,
        "metadata": {
            "clabe": "000000000000000000",
            "bankCode": 40012,
            "accountType": 40,
            "trackingKey": payment.tracking_key,
            "externalMetadata": {"charge_id": "ch_1"},
        },
    }
    # What is sent is that event, with the amount as the JSON number Pey writes.
    body = payment.webhook_body()
    assert json.loads(body, parse_float=Decimal) == event
    assert b'"amount":150.50,' in body


def test_a_push_payment_has_its_own_event_without_a_qr(
    api: FakePeyApi, client: FakePeyClient
) -> None:
    push = client.create_push(
        amount=Decimal("80.00"),
        phone_number="5512345678",
        concept="Pedido 1002",
        expiration_seconds=360,
    )

    event = api.pay_push(push.transaction_id).webhook_event()

    assert event["type"] == "codi.pn.payment_received"
    assert event["transactionId"] == push.transaction_id
    assert "codiQrId" not in event
    # The payer's phone is nowhere in what the fake says about the payment.
    assert "5512345678" not in repr(event)


def test_a_link_payment_is_announced_as_the_link_being_paid(
    api: FakePeyApi, client: FakePeyClient
) -> None:
    link = client.create_payment_link(
        amount=Decimal("300.00"),
        success_url="https://tienda.example/gracias",
        back_url="https://tienda.example/carrito",
        client_reference_id="ch_3",
    )
    payment = api.pay_link(link.id, payment_method="CARD", fee=Decimal("10.80"))

    event = payment.webhook_event()

    assert event["type"] == "payment_link.status_updated"
    assert (event["paymentLinkId"], event["status"]) == (link.id, "PAID")
    assert (event["clientReferenceId"], event["remainingAmount"]) == ("ch_3", Decimal(0))
    assert event["transactions"] == [
        {
            "transactionId": payment.transaction_id,
            "paymentMethod": "CARD",
            "datePaid": int(START.timestamp()),
            "amount": Decimal("310.80"),
            # A card has no CLABE behind it.
            "metadata": {"externalMetadata": {}},
        }
    ]


# --- Outliving a restart -------------------------------------------------------


def test_what_was_created_and_paid_outlives_the_process(clock: Clock, tmp_path: Path) -> None:
    state_file = tmp_path / "fake-pey.json"
    first = FakePeyApi(now=clock, state_file=state_file)
    with FakePeyClient("store-a-key", api=first, sleep=lambda _: None) as client:
        qr_id = create_qr(client)
        push = client.create_push(
            amount=Decimal("80.00"),
            phone_number="5512345678",
            concept="Pedido 1002",
            expiration_seconds=360,
        )
        link = client.create_payment_link(
            amount=Decimal("300.00"),
            success_url="https://tienda.example/gracias",
            back_url="https://tienda.example/carrito",
            client_reference_id="ch_3",
        )
        paid = first.pay_qr(qr_id)
        first.pay_link(link.id)

    second = FakePeyApi(now=clock, state_file=state_file)

    with FakePeyClient("store-a-key", api=second, sleep=lambda _: None) as client:
        before = client.get_transaction(paid.transaction_id)
        assert (before.is_paid, before.base_amount) == (True, Decimal("150.50"))
        assert client.get_payment_link(link.id).status == "PAID"
        # A QR and a push from before the restart can still be paid after it.
        again = second.pay_qr(qr_id)
        assert client.get_transaction(again.transaction_id).payable_id == qr_id
        assert not client.get_transaction(push.transaction_id).is_paid
        second.pay_push(push.transaction_id)
        assert client.get_transaction(push.transaction_id).is_paid
    with pytest.raises(FakePaymentError, match="already paid"):
        second.pay_link(link.id)
    # Expiry is kept too, to the second.
    clock.advance(600)
    with pytest.raises(FakePaymentError, match="expired"):
        second.pay_qr(qr_id)


def test_the_state_file_holds_no_key_and_no_phone(clock: Clock, tmp_path: Path) -> None:
    state_file = tmp_path / "fake-pey.json"
    api = FakePeyApi(now=clock, state_file=state_file)
    with FakePeyClient("store-a-key", api=api, sleep=lambda _: None) as client:
        client.create_push(
            amount=Decimal("80.00"),
            phone_number="5512345678",
            concept="Pedido 1002",
            expiration_seconds=360,
        )

    kept = state_file.read_text(encoding="utf-8")

    assert "store-a-key" not in kept
    assert "5512345678" not in kept
    assert not list(tmp_path.glob("*.tmp"))


def test_reset_empties_the_state_file_too(clock: Clock, tmp_path: Path) -> None:
    state_file = tmp_path / "fake-pey.json"
    api = FakePeyApi(now=clock, state_file=state_file)
    with FakePeyClient("store-a-key", api=api, sleep=lambda _: None) as client:
        qr_id = create_qr(client)

    api.reset()

    with pytest.raises(FakePaymentError, match="no such QR"):
        FakePeyApi(now=clock, state_file=state_file).pay_qr(qr_id)


@pytest.mark.parametrize(
    "content",
    ["not json", "[]", '{"version": 99, "qrs": [], "links": [], "transactions": []}',
     '{"version": 1, "qrs": [{"id": "A"}], "links": [], "transactions": []}',
     '{"version": 1, "qrs": [], "links": [], "transactions": [{"base": "abc"}]}'],
)  # fmt: skip
def test_a_state_file_that_cannot_be_used_is_ignored_and_then_replaced(
    clock: Clock, tmp_path: Path, caplog: pytest.LogCaptureFixture, content: str
) -> None:
    state_file = tmp_path / "fake-pey.json"
    state_file.write_text(content, encoding="utf-8")

    api = FakePeyApi(now=clock, state_file=state_file)

    assert "could not read its state file" in caplog.text
    with FakePeyClient("store-a-key", api=api, sleep=lambda _: None) as client:
        qr_id = create_qr(client)
    assert FakePeyApi(now=clock, state_file=state_file).pay_qr(qr_id).payable_id == qr_id


def test_a_state_file_that_cannot_be_written_does_not_stop_the_fake(
    clock: Clock, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    api = FakePeyApi(now=clock, state_file=tmp_path / "no-such-folder" / "fake-pey.json")

    with FakePeyClient("store-a-key", api=api, sleep=lambda _: None) as client:
        qr_id = create_qr(client)

    assert api.pay_qr(qr_id).payable_id == qr_id
    assert "could not write its state file" in caplog.text


def test_the_process_wide_fake_keeps_its_state_where_the_environment_says(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_file = tmp_path / "fake-pey.json"
    monkeypatch.setenv(STATE_FILE_VARIABLE, str(state_file))
    default_fake_api.cache_clear()
    try:
        with FakePeyClient("store-a-key") as client:
            qr = client.create_qr(
                amount=Decimal("1.00"), concept="Pedido 1", expiration_seconds=600
            )
        default_fake_api.cache_clear()

        assert default_fake_api().pay_qr(qr.id).amount == Decimal("1.00")
    finally:
        default_fake_api.cache_clear()
