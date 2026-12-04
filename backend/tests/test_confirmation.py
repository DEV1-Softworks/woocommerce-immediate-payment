"""Deciding what a payment does to a charge, by asking the (fake) Pey with the store's key.

The charges are created through the API, so every instrument is one the fake really holds,
with the metadata the backend really sends.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from cobro_inmediato.charges import (
    INSTRUMENT_LIFETIME,
    METHOD_PUSH,
    PAYMENT_APPLIED,
    STATUS_AMOUNT_MISMATCH,
    STATUS_EXPIRED,
    STATUS_PAID,
    STATUS_PENDING,
    Charge,
    ChargeBook,
)
from cobro_inmediato.confirmation import (
    EVENT_AMOUNT_MISMATCH,
    EVENT_EXPIRED,
    EVENT_EXTRA_PAYMENT,
    EVENT_PAID,
    EXPIRY_GRACE,
    GIVE_UP_AFTER,
    NOT_OURS,
    NOT_PAID,
    REASON_UNVERIFIED,
    Confirmation,
    give_up,
)
from pey_client import FakePeyApi, FakePeyClient, PeyServerError, Transaction
from tests.support import (
    ORDER_KEY_HASH,
    PEY_API_KEY,
    TABLE_NAME,
    Backend,
    Clock,
    ConnectedStore,
)

OTHER_KEY = "pey-live-key-of-ANOTHER-merchant-9876543210"  # gitleaks:allow
EXPIRED_AFTER = INSTRUMENT_LIFETIME + EXPIRY_GRACE


@pytest.fixture
def book(backend: Backend) -> ChargeBook:
    return ChargeBook(table_name=TABLE_NAME, dynamodb=backend.dynamodb)


@pytest.fixture
def sent() -> list[dict[str, Any]]:
    return []


@pytest.fixture
def confirmation(
    store: ConnectedStore, pey: FakePeyApi, book: ChargeBook, sent: list[dict[str, Any]]
) -> Confirmation:
    return confirming(store.store_id, pey, book, sent)


def confirming(
    store_id: str,
    pey: FakePeyApi,
    book: ChargeBook,
    sent: list[dict[str, Any]],
    *,
    api_key: str = PEY_API_KEY,
) -> Confirmation:
    def send(queue: str, message: dict[str, Any]) -> None:
        assert queue == "notifications"
        sent.append(message)

    return Confirmation(
        pey=FakePeyClient(api_key, api=pey, sleep=lambda _: None),
        book=book,
        store_id=store_id,
        send=send,
    )


def stored(book: ChargeBook, charge: dict[str, Any]) -> Charge:
    found = book.get(charge["charge_id"])
    assert found is not None
    return found


def qr_id(book: ChargeBook, charge: dict[str, Any], number: int = 1) -> str:
    instrument = stored(book, charge).instrument(number)
    assert instrument is not None
    assert instrument.qr_id is not None
    return instrument.qr_id


def gets(pey: FakePeyApi) -> list[str]:
    return [call for call in pey.calls if call.startswith("GET")]


# --- A webhook announced a transaction ------------------------------------------------


def test_a_paid_qr_pays_its_charge_and_the_store_is_told(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)
    payment = pey.pay_qr(qr_id(book, charge))
    clock.advance(timedelta(seconds=30))

    outcome = confirmation.transaction(payment.transaction_id, now=clock.now)

    assert outcome == "applied"
    after = stored(book, charge)
    assert after.status == STATUS_PAID
    assert after.closing_transaction_id == payment.transaction_id
    assert sent == [
        {
            "store_id": store.store_id,
            "id": f"{charge['charge_id']}.paid",
            "body": {
                "type": EVENT_PAID,
                "charge_id": charge["charge_id"],
                "order_id": "1001",
                "order_key_hash": ORDER_KEY_HASH,
                "status": STATUS_PAID,
                "amount": "150.00",
                "occurred_at": clock.now.isoformat(timespec="seconds"),
                "payment": {
                    "transaction_id": payment.transaction_id,
                    "amount": "150.00",
                    "paid_at": payment.date_paid.replace(microsecond=0).isoformat(),
                    "tracking_key": sent[0]["body"]["payment"]["tracking_key"],
                },
            },
        }
    ]
    assert sent[0]["body"]["payment"]["tracking_key"].isdecimal()


def test_the_same_transaction_twice_changes_the_charge_once_and_repeats_the_same_notification(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)
    payment = pey.pay_qr(qr_id(book, charge))
    confirmation.transaction(payment.transaction_id, now=clock.now)
    first = stored(book, charge)

    clock.advance(timedelta(minutes=5))
    again = confirmation.transaction(payment.transaction_id, now=clock.now)

    assert again == "applied"
    assert stored(book, charge) == first
    assert len(book.payments(charge["charge_id"])) == 1
    # The store tells them apart by the id, and sees the same content.
    assert len(sent) == 2
    assert sent[0] == sent[1]


def test_a_paid_push_request_pays_its_charge(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store, METHOD_PUSH)
    instrument = stored(book, charge).instrument(1)
    assert instrument is not None
    assert instrument.transaction_id is not None

    assert confirmation.transaction(instrument.transaction_id, now=clock.now) == NOT_PAID
    assert stored(book, charge).status == STATUS_PENDING
    assert sent == []

    pey.pay_push(instrument.transaction_id)

    assert confirmation.transaction(instrument.transaction_id, now=clock.now) == "applied"
    assert stored(book, charge).status == STATUS_PAID
    assert [message["body"]["type"] for message in sent] == [EVENT_PAID]


def test_a_paid_link_pays_its_charge_and_each_payment_is_confirmed_as_a_transaction(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store, "link")
    instrument = stored(book, charge).instrument(1)
    assert instrument is not None
    assert instrument.link_id is not None

    assert confirmation.payment_link(instrument.link_id, now=clock.now) == NOT_PAID

    # A card payment: the payer was charged a fee on top, and the charge's amount is the base.
    payment = pey.pay_link(instrument.link_id, payment_method="CARD", fee=Decimal("5.40"))
    pey.calls.clear()

    assert confirmation.payment_link(instrument.link_id, now=clock.now) == "applied"
    assert gets(pey) == [
        f"GET /payment-link/{instrument.link_id}",
        f"GET /transaction/{payment.transaction_id}",
    ]
    after = stored(book, charge)
    assert after.status == STATUS_PAID
    assert after.closing_transaction_id == payment.transaction_id
    assert sent[0]["body"]["payment"]["amount"] == "150.00"


def test_a_second_payment_of_the_same_qr_is_an_extra_payment_and_pays_nothing(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)
    first = pey.pay_qr(qr_id(book, charge))
    second = pey.pay_qr(qr_id(book, charge))
    confirmation.transaction(first.transaction_id, now=clock.now)
    paid = stored(book, charge)

    outcome = confirmation.transaction(second.transaction_id, now=clock.now)

    assert outcome == "duplicate"
    assert stored(book, charge) == paid
    assert paid.closing_transaction_id == first.transaction_id
    extra = sent[1]
    assert extra["id"] == f"{charge['charge_id']}.extra_payment.{second.transaction_id}"
    assert extra["body"]["type"] == EVENT_EXTRA_PAYMENT
    assert extra["body"]["reason"] == "duplicate"
    assert extra["body"]["status"] == STATUS_PAID
    assert extra["body"]["payment"]["transaction_id"] == second.transaction_id


def test_a_payment_of_another_amount_does_not_pay_the_charge(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)
    payment = pey.pay_qr(qr_id(book, charge), amount=Decimal("149.99"))

    outcome = confirmation.transaction(payment.transaction_id, now=clock.now)

    assert outcome == "amount_mismatch"
    assert stored(book, charge).status == STATUS_AMOUNT_MISMATCH
    [message] = sent
    assert message["id"] == f"{charge['charge_id']}.amount_mismatch"
    assert message["body"]["type"] == EVENT_AMOUNT_MISMATCH
    assert message["body"]["amount"] == "150.00"
    assert message["body"]["payment"]["amount"] == "149.99"


def test_a_transaction_pey_does_not_know_under_this_key_is_not_ours(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)

    assert confirmation.transaction("01JUNKNOWNTRANSACTION00000", now=clock.now) == NOT_OURS
    assert confirmation.transaction("../../payment-link/x", now=clock.now) == NOT_OURS
    assert confirmation.payment_link("01JUNKNOWNLINK000000000000", now=clock.now) == NOT_OURS

    assert stored(book, charge).status == STATUS_PENDING
    assert sent == []


def test_a_payment_the_merchant_collected_outside_the_plugin_is_not_ours(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)
    # The same Pey key, used from Pey's own app: no metadata of ours.
    with FakePeyClient(PEY_API_KEY, api=pey) as client:
        counter_sale = client.create_qr(
            amount=Decimal("150.00"), concept="Mostrador", expiration_seconds=360
        )
    payment = pey.pay_qr(counter_sale.id)

    assert confirmation.transaction(payment.transaction_id, now=clock.now) == NOT_OURS
    assert stored(book, charge).status == STATUS_PENDING
    assert sent == []


@pytest.mark.parametrize("claimed_store", ["victim", "attacker"])
def test_another_merchant_cannot_pay_a_charge_with_a_transaction_of_their_own(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    sent: list[dict[str, Any]],
    claimed_store: str,
) -> None:
    # The victim's charge, and an attacker who is a connected store with a Pey key of their
    # own. They create a QR at Pey that names the victim's charge, pay it to themselves and
    # let Pey announce it on their own webhook.
    charge = backend.charge(store)
    attacker = backend.connected_store()
    with FakePeyClient(OTHER_KEY, api=pey) as client:
        forged = client.create_qr(
            amount=Decimal("150.00"),
            concept="Pedido 1001",
            expiration_seconds=360,
            metadata={
                "charge_id": charge["charge_id"],
                "store_id": store.store_id if claimed_store == "victim" else attacker.store_id,
                "order_id": "1001",
                "instrument": "1",
            },
        )
    payment = pey.pay_qr(forged.id)

    as_attacker = confirming(attacker.store_id, pey, book, sent, api_key=OTHER_KEY)
    assert as_attacker.transaction(payment.transaction_id, now=clock.now) == NOT_OURS
    # And the victim's own key does not even see the transaction.
    as_victim = confirming(store.store_id, pey, book, sent)
    assert as_victim.transaction(payment.transaction_id, now=clock.now) == NOT_OURS

    assert stored(book, charge).status == STATUS_PENDING
    assert book.payments(charge["charge_id"]) == []
    assert sent == []


@pytest.mark.parametrize(
    "metadata",
    [
        {"instrument": "2"},
        {"instrument": "0"},
        {"instrument": "one"},
        {"instrument": "\u0661"},  # a digit, but not an ASCII one
        {"instrument": "1" * 400},
        {"instrument": None},
        {"store_id": "st_ffffffffffffffffffffffff"},
        {"charge_id": "ch_" + "0" * 32},
    ],
)
def test_a_transaction_must_name_the_charge_the_store_and_an_instrument_of_it(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
    metadata: dict[str, str | None],
) -> None:
    charge = backend.charge(store)
    claimed = {
        "charge_id": charge["charge_id"],
        "store_id": store.store_id,
        "instrument": "1",
        **metadata,
    }
    with FakePeyClient(PEY_API_KEY, api=pey) as client:
        other = client.create_qr(
            amount=Decimal("150.00"),
            concept="Otro",
            expiration_seconds=360,
            metadata={name: value for name, value in claimed.items() if value is not None},
        )
    payment = pey.pay_qr(other.id)

    assert confirmation.transaction(payment.transaction_id, now=clock.now) == NOT_OURS
    assert stored(book, charge).status == STATUS_PENDING
    assert sent == []


def test_a_qr_payment_must_come_through_the_qr_of_the_instrument_it_names(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)
    # Right metadata, wrong QR: not the one this charge created.
    with FakePeyClient(PEY_API_KEY, api=pey) as client:
        copy = client.create_qr(
            amount=Decimal("150.00"),
            concept="Copia",
            expiration_seconds=360,
            metadata={
                "charge_id": charge["charge_id"],
                "store_id": store.store_id,
                "instrument": "1",
            },
        )
    payment = pey.pay_qr(copy.id)

    assert confirmation.transaction(payment.transaction_id, now=clock.now) == NOT_OURS
    assert sent == []


def test_a_qr_payment_counts_whatever_pey_calls_what_was_paid(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    sent: list[dict[str, Any]],
) -> None:
    # Pey does not document what `payableId` holds. If it is not the QR's id, the QR's own
    # list of transactions settles whether the payment came through it.
    class OtherPayableIds(FakePeyClient):
        def get_transaction(self, transaction_id: str) -> Transaction:
            found = super().get_transaction(transaction_id)
            return replace(found, payable_id="01JSOMETHINGELSEENTIRELY00")

    charge = backend.charge(store)
    payment = pey.pay_qr(qr_id(book, charge))
    pey.calls.clear()
    confirmation = Confirmation(
        pey=OtherPayableIds(PEY_API_KEY, api=pey, sleep=lambda _: None),
        book=book,
        store_id=store.store_id,
        send=lambda queue, message: sent.append(message),
    )

    assert confirmation.transaction(payment.transaction_id, now=clock.now) == PAYMENT_APPLIED

    assert stored(book, charge).status == STATUS_PAID
    assert gets(pey) == [
        f"GET /transaction/{payment.transaction_id}",
        f"GET /transaction/codi/qr/{qr_id(book, charge)}",
    ]


def test_a_qr_payment_pey_reports_under_its_qr_needs_no_second_question(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
) -> None:
    charge = backend.charge(store)
    payment = pey.pay_qr(qr_id(book, charge))
    pey.calls.clear()

    confirmation.transaction(payment.transaction_id, now=clock.now)

    assert gets(pey) == [f"GET /transaction/{payment.transaction_id}"]


def test_a_payment_through_an_instrument_whose_creation_was_never_answered_still_counts(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    # Pey created the push request and its answer got lost: the charge is `failed`, holds no
    # transaction id, and the request reached the phone all the same.
    charge = backend.charge(store, METHOD_PUSH)
    read = stored(book, charge)
    instrument = read.instrument(1)
    assert instrument is not None
    assert instrument.transaction_id is not None
    book.save(
        read,
        replace(
            read.not_created(1, "pey_outcome_unknown"),
            instruments=(replace(instrument, state="failed", transaction_id=None),),
        ),
    )

    pey.pay_push(instrument.transaction_id)

    assert confirmation.transaction(instrument.transaction_id, now=clock.now) == "applied"
    assert stored(book, charge).status == STATUS_PAID
    assert [message["body"]["type"] for message in sent] == [EVENT_PAID]


def test_a_link_of_another_merchant_is_not_ours(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)
    with FakePeyClient(OTHER_KEY, api=pey) as client:
        theirs = client.create_payment_link(
            amount=Decimal("150.00"),
            success_url="https://otra.example/ok",
            back_url="https://otra.example/back",
            client_reference_id=charge["charge_id"],
        )
    pey.pay_link(theirs.id)

    # Under the victim's key Pey refuses the link; under the attacker's it names a charge
    # of another store.
    assert confirmation.payment_link(theirs.id, now=clock.now) == NOT_OURS
    attacker = backend.connected_store()
    as_attacker = confirming(attacker.store_id, pey, book, sent, api_key=OTHER_KEY)
    assert as_attacker.payment_link(theirs.id, now=clock.now) == NOT_OURS

    assert stored(book, charge).status == STATUS_PENDING
    assert sent == []


def test_a_link_that_names_a_charge_without_being_its_link_is_not_ours(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    # The charge has a QR, not a link. A link made by hand with the same key and the
    # charge's id as its reference pays nothing.
    charge = backend.charge(store)
    with FakePeyClient(PEY_API_KEY, api=pey) as client:
        by_hand = client.create_payment_link(
            amount=Decimal("1.00"),
            success_url="https://tienda.example/ok",
            back_url="https://tienda.example/back",
            client_reference_id=charge["charge_id"],
        )
    pey.pay_link(by_hand.id)

    assert confirmation.payment_link(by_hand.id, now=clock.now) == NOT_OURS
    assert stored(book, charge).status == STATUS_PENDING
    assert sent == []


# --- Time passed: reviewing an open charge --------------------------------------------


def test_a_review_of_an_unpaid_charge_in_time_changes_nothing(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)
    before = stored(book, charge)
    pey.calls.clear()

    assert confirmation.review(before, now=clock.now) == STATUS_PENDING

    assert gets(pey) == [f"GET /transaction/codi/qr/{qr_id(book, charge)}"]
    assert stored(book, charge) == before
    assert sent == []


def test_a_review_finds_a_payment_whose_webhook_never_came(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)
    payment = pey.pay_qr(qr_id(book, charge))

    assert confirmation.review(stored(book, charge), now=clock.now) == STATUS_PAID

    assert stored(book, charge).closing_transaction_id == payment.transaction_id
    assert [message["id"] for message in sent] == [f"{charge['charge_id']}.paid"]


def test_a_charge_expires_only_after_its_time_and_the_grace_and_the_store_is_told(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)

    clock.advance(EXPIRED_AFTER - timedelta(seconds=1))
    assert confirmation.review(stored(book, charge), now=clock.now) == STATUS_PENDING
    assert sent == []

    clock.advance(timedelta(seconds=1))
    pey.calls.clear()
    assert confirmation.review(stored(book, charge), now=clock.now) == STATUS_EXPIRED

    # Pey was asked first.
    assert gets(pey) == [f"GET /transaction/codi/qr/{qr_id(book, charge)}"]
    after = stored(book, charge)
    assert (after.status, after.closed_at) == (STATUS_EXPIRED, clock.now)
    assert sent == [
        {
            "store_id": store.store_id,
            "id": f"{charge['charge_id']}.expired",
            "body": {
                "type": EVENT_EXPIRED,
                "charge_id": charge["charge_id"],
                "order_id": "1001",
                "order_key_hash": ORDER_KEY_HASH,
                "status": STATUS_EXPIRED,
                "amount": "150.00",
                "occurred_at": clock.now.isoformat(timespec="seconds"),
            },
        }
    ]


def test_a_charge_paid_in_its_last_second_is_paid_not_expired(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)
    pey.pay_qr(qr_id(book, charge))
    clock.advance(EXPIRED_AFTER + timedelta(minutes=10))

    assert confirmation.review(stored(book, charge), now=clock.now) == STATUS_PAID

    assert [message["body"]["type"] for message in sent] == [EVENT_PAID]


def test_a_charge_is_not_expired_when_pey_cannot_be_asked(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)
    clock.advance(EXPIRED_AFTER + timedelta(minutes=1))
    for _ in range(3):
        pey.fail_next(503, "SERVICE_UNAVAILABLE")

    with pytest.raises(PeyServerError):
        confirmation.review(stored(book, charge), now=clock.now)

    assert stored(book, charge).status == STATUS_PENDING
    assert sent == []


def test_every_instrument_is_asked_about_and_an_old_one_that_was_paid_pays_the_charge(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)
    backend.switch(store, charge["charge_id"], METHOD_PUSH)
    backend.switch(store, charge["charge_id"], "link")
    read = stored(book, charge)
    push, link = read.instrument(2), read.instrument(3)
    assert push is not None
    assert link is not None
    # The buyer paid the QR they had photographed before switching.
    payment = pey.pay_qr(qr_id(book, charge))
    pey.calls.clear()

    assert confirmation.review(read, now=clock.now) == STATUS_PAID

    assert gets(pey) == [
        f"GET /transaction/codi/qr/{qr_id(book, charge)}",
        f"GET /transaction/{push.transaction_id}",
        f"GET /payment-link/{link.link_id}",
    ]
    assert stored(book, charge).closing_transaction_id == payment.transaction_id


def test_two_instruments_paid_pay_the_charge_once_and_the_other_is_an_extra_payment(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)
    backend.switch(store, charge["charge_id"], METHOD_PUSH)
    read = stored(book, charge)
    push = read.instrument(2)
    assert push is not None
    assert push.transaction_id is not None
    pey.pay_push(push.transaction_id)
    pey.pay_qr(qr_id(book, charge))

    assert confirmation.review(read, now=clock.now) == STATUS_PAID

    assert len(book.payments(charge["charge_id"])) == 2
    assert sorted(message["body"]["type"] for message in sent) == [
        EVENT_EXTRA_PAYMENT,
        EVENT_PAID,
    ]
    [extra] = [m for m in sent if m["body"]["type"] == EVENT_EXTRA_PAYMENT]
    assert extra["body"]["reason"] == "duplicate"


def test_a_charge_with_an_instrument_being_created_is_not_expired_yet(
    backend: Backend,
    store: ConnectedStore,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)
    clock.advance(EXPIRED_AFTER + timedelta(minutes=1))
    read = stored(book, charge)
    # Another function is at Pey right now, asking for a push request.
    busy = book.save(read, read.adding(METHOD_PUSH, phone_last4="5678", now=clock.now))

    assert confirmation.review(busy, now=clock.now) == STATUS_PENDING
    assert sent == []


def test_a_charge_that_never_got_an_instrument_expires_without_asking_pey(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    pey.fail_next(400, "INVALID_PARAMETER")
    charge = backend.charge(store)
    assert charge["status"] == "failed"
    clock.advance(EXPIRED_AFTER)
    pey.calls.clear()

    assert confirmation.review(stored(book, charge), now=clock.now) == STATUS_EXPIRED
    assert pey.calls == []
    assert [message["body"]["type"] for message in sent] == [EVENT_EXPIRED]


def test_a_payment_that_arrives_after_the_charge_expired_is_late_and_pays_nothing(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)
    clock.advance(EXPIRED_AFTER)
    confirmation.review(stored(book, charge), now=clock.now)
    expired = stored(book, charge)
    # The fake keeps its own time: for it the QR is still alive.
    payment = pey.pay_qr(qr_id(book, charge))

    assert confirmation.transaction(payment.transaction_id, now=clock.now) == "late"

    assert stored(book, charge) == expired
    late = sent[-1]
    assert late["id"] == f"{charge['charge_id']}.extra_payment.{payment.transaction_id}"
    assert late["body"]["type"] == EVENT_EXTRA_PAYMENT
    assert late["body"]["reason"] == "late"
    assert late["body"]["status"] == STATUS_EXPIRED


def test_an_instrument_pey_no_longer_knows_counts_as_unpaid(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    clock: Clock,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    charge = backend.charge(store)
    read = stored(book, charge)
    # The merchant replaced the key with one of another Pey account.
    pey.reset()
    clock.advance(EXPIRED_AFTER)

    assert confirmation.review(read, now=clock.now) == STATUS_EXPIRED
    assert "pey does not know an instrument of a charge" in caplog.text


# --- Giving up -----------------------------------------------------------------------


def test_a_charge_that_could_not_be_verified_for_a_day_is_expired_and_says_so(
    backend: Backend,
    store: ConnectedStore,
    book: ChargeBook,
    clock: Clock,
    sent: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    charge = backend.charge(store)
    read = stored(book, charge)

    def send(queue: str, message: dict[str, Any]) -> None:
        sent.append(message)

    almost = clock.now + INSTRUMENT_LIFETIME + GIVE_UP_AFTER - timedelta(seconds=1)
    assert give_up(book, read, now=almost, send=send) is False
    assert stored(book, charge).status == STATUS_PENDING

    at_last = almost + timedelta(seconds=1)
    assert give_up(book, read, now=at_last, send=send) is True

    assert stored(book, charge).status == STATUS_EXPIRED
    [message] = sent
    assert message["id"] == f"{charge['charge_id']}.expired"
    assert message["body"]["type"] == EVENT_EXPIRED
    assert message["body"]["reason"] == REASON_UNVERIFIED
    assert "charge expired without an answer from pey" in caplog.text
    # Once.
    assert give_up(book, read, now=at_last, send=send) is False
    assert give_up(book, stored(book, charge), now=at_last, send=send) is False
    assert len(sent) == 1


def test_times_in_a_notification_are_utc(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    book: ChargeBook,
    confirmation: Confirmation,
    sent: list[dict[str, Any]],
) -> None:
    charge = backend.charge(store)
    pey.pay_qr(qr_id(book, charge))
    mexico_city = datetime(2026, 12, 4, 12, 0, tzinfo=UTC).astimezone()

    confirmation.review(stored(book, charge), now=mexico_city)

    assert sent[0]["body"]["occurred_at"].endswith("+00:00")
    assert sent[0]["body"]["payment"]["paid_at"].endswith("+00:00")
