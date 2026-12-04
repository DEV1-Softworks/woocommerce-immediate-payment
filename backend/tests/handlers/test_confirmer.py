"""The confirmer: from "Pey says this was paid" on a queue to a charge that is paid."""

from decimal import Decimal
from typing import Any

import pytest

from cobro_inmediato import queues
from cobro_inmediato.credentials import CredentialKind
from cobro_inmediato.handlers import confirmer
from pey_client import FakePeyApi, FakePeyClient
from tests.support import (
    PAYER_CLABE,
    PEY_API_KEY,
    Backend,
    Clock,
    ConnectedStore,
    logged,
    payment_event,
)


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retries come back at once, and the Pey client does not sleep between its own."""
    monkeypatch.setattr(queues, "FIRST_RETRY", queues.FIRST_RETRY * 0)
    monkeypatch.setattr(
        confirmer, "create_pey_client", lambda key: FakePeyClient(key, sleep=lambda _: None)
    )


def qr_of(backend: Backend, charge: dict[str, Any]) -> str:
    stored = backend.items(f"CHARGE#{charge['charge_id']}")[0]
    return str(stored["instruments"]["L"][0]["M"]["qr_id"]["S"])


def ask(backend: Backend, store: ConnectedStore, pey_id: str, kind: str = "transaction") -> None:
    queues.send(queues.CONFIRMATIONS, {"kind": kind, "store_id": store.store_id, "id": pey_id})


def test_a_webhook_of_a_real_payment_ends_with_the_charge_paid_and_a_notification(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock
) -> None:
    charge = backend.charge(store)
    payment = pey.pay_qr(qr_of(backend, charge))
    assert backend.pey_webhook(store.store_id, payment_event(payment)).status == 200

    assert backend.work(queues.CONFIRMATIONS) == 1

    shown = backend.show(store, charge["charge_id"])
    assert shown["status"] == "paid"
    assert shown["transaction_id"] == payment.transaction_id
    assert shown["closed_at"] == clock.now.isoformat(timespec="seconds")
    assert "qr_string" not in shown
    [notification] = backend.waiting(queues.NOTIFICATIONS)
    assert notification["store_id"] == store.store_id
    assert notification["id"] == f"{charge['charge_id']}.paid"
    assert notification["body"]["type"] == "charge.paid"
    assert backend.waiting(queues.CONFIRMATIONS) == []
    assert backend.waiting(queues.CONFIRMATIONS, dead=True) == []


def test_the_same_webhook_delivered_twice_changes_the_charge_once(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    charge = backend.charge(store)
    payment = pey.pay_qr(qr_of(backend, charge))
    event = payment_event(payment)

    # Twice with the same id, and once more as a new delivery of the same event.
    backend.pey_webhook(store.store_id, event, webhook_id="msg_one")
    backend.pey_webhook(store.store_id, event, webhook_id="msg_one")
    backend.pey_webhook(store.store_id, event, webhook_id="msg_two")
    backend.work(queues.CONFIRMATIONS)

    payments = [
        item
        for item in backend.items(f"CHARGE#{charge['charge_id']}")
        if item["sk"]["S"].startswith("PAYMENT#")
    ]
    assert len(payments) == 1
    assert backend.show(store, charge["charge_id"])["status"] == "paid"
    # The store hears the same notification, with the same id, for each new delivery.
    assert {message["id"] for message in backend.waiting(queues.NOTIFICATIONS)} == {
        f"{charge['charge_id']}.paid"
    }


def test_a_webhook_alone_pays_nothing(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    # Signed by Pey's secret, about a transaction Pey itself does not hold.
    charge = backend.charge(store)
    forged = {
        "type": "codi.qr.payment_received",
        "amount": 150.0,
        "transactionId": "01JFORGEDTRANSACTION000000",
        "codiQrId": qr_of(backend, charge),
        "metadata": {"externalMetadata": {"charge_id": charge["charge_id"]}},
    }
    assert backend.pey_webhook(store.store_id, forged).status == 200

    backend.work(queues.CONFIRMATIONS)

    assert backend.show(store, charge["charge_id"])["status"] == "pending"
    assert backend.waiting(queues.NOTIFICATIONS) == []
    assert backend.waiting(queues.CONFIRMATIONS) == []


def test_a_paid_link_is_confirmed_through_the_link(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    charge = backend.charge(store, "link")
    stored = backend.items(f"CHARGE#{charge['charge_id']}")[0]
    link_id = stored["instruments"]["L"][0]["M"]["link_id"]["S"]
    payment = pey.pay_link(link_id)
    backend.pey_webhook(store.store_id, payment_event(payment))

    backend.work(queues.CONFIRMATIONS)

    assert backend.show(store, charge["charge_id"])["status"] == "paid"


def test_a_link_event_before_anything_was_paid_is_dropped_not_retried(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    charge = backend.charge(store, "link")
    stored = backend.items(f"CHARGE#{charge['charge_id']}")[0]
    ask(backend, store, stored["instruments"]["L"][0]["M"]["link_id"]["S"], kind="link")

    assert backend.work(queues.CONFIRMATIONS) == 1

    assert backend.show(store, charge["charge_id"])["status"] == "pending"
    assert backend.waiting(queues.CONFIRMATIONS) == []


def test_a_transaction_pey_announced_but_does_not_show_as_paid_is_tried_again(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, caplog: pytest.LogCaptureFixture
) -> None:
    charge = backend.charge(store, "push")
    stored = backend.items(f"CHARGE#{charge['charge_id']}")[0]
    transaction_id = stored["instruments"]["L"][0]["M"]["transaction_id"]["S"]
    ask(backend, store, transaction_id)

    backend.runner.run_once(queues.CONFIRMATIONS)

    assert "pey does not show the announced transaction as paid" in logged(caplog)
    assert len(backend.waiting(queues.CONFIRMATIONS)) == 1

    pey.pay_push(transaction_id)
    backend.work(queues.CONFIRMATIONS)

    assert backend.show(store, charge["charge_id"])["status"] == "paid"
    assert backend.waiting(queues.CONFIRMATIONS) == []


def test_when_pey_cannot_be_asked_the_message_stays_and_is_done_later(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, caplog: pytest.LogCaptureFixture
) -> None:
    charge = backend.charge(store)
    payment = pey.pay_qr(qr_of(backend, charge))
    ask(backend, store, payment.transaction_id)
    for _ in range(3):
        pey.fail_next(503, "SERVICE_UNAVAILABLE")

    backend.runner.run_once(queues.CONFIRMATIONS)

    assert backend.show(store, charge["charge_id"])["status"] == "pending"
    assert "GET /transaction/{id} returned 503" in logged(caplog)
    assert len(backend.waiting(queues.CONFIRMATIONS)) == 1

    backend.work(queues.CONFIRMATIONS)

    assert backend.show(store, charge["charge_id"])["status"] == "paid"


def test_a_message_that_never_succeeds_ends_in_the_dead_letter_queue(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    ask(backend, store, "01JNEVERWORKS0000000000000")
    for _ in range(100):
        pey.fail_next(503, "SERVICE_UNAVAILABLE")

    for _ in range(30):
        backend.runner.run_once(queues.CONFIRMATIONS)

    assert backend.waiting(queues.CONFIRMATIONS) == []
    [dead] = backend.waiting(queues.CONFIRMATIONS, dead=True)
    assert dead["id"] == "01JNEVERWORKS0000000000000"


def test_one_message_that_fails_does_not_hold_back_the_rest_of_its_batch(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    charge = backend.charge(store)
    payment = pey.pay_qr(qr_of(backend, charge))
    queues.send(queues.CONFIRMATIONS, {"kind": "nonsense"})
    ask(backend, store, payment.transaction_id)

    backend.runner.run_once(queues.CONFIRMATIONS)

    assert backend.show(store, charge["charge_id"])["status"] == "paid"
    assert backend.waiting(queues.CONFIRMATIONS) == [{"kind": "nonsense"}]


@pytest.mark.parametrize(
    "message",
    [
        {"kind": "refund", "store_id": "st_0123456789abcdef01234567", "id": "01TX"},
        {"kind": "transaction", "store_id": "nobody", "id": "01TX"},
        {"kind": "transaction", "store_id": "st_0123456789abcdef01234567", "id": "../01TX"},
        {"kind": "transaction", "store_id": "st_0123456789abcdef01234567"},
        {"kind": "transaction", "store_id": "st_0123456789abcdef01234567", "id": 7},
    ],
)
def test_a_malformed_message_is_a_defect_and_never_reaches_pey(
    backend: Backend, pey: FakePeyApi, message: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    queues.send(queues.CONFIRMATIONS, message)
    pey.calls.clear()

    backend.runner.run_once(queues.CONFIRMATIONS)

    assert pey.calls == []
    assert "defect: TypeError" in logged(caplog)
    assert len(backend.waiting(queues.CONFIRMATIONS)) == 1


def test_a_message_for_a_store_without_a_key_is_dropped(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, caplog: pytest.LogCaptureFixture
) -> None:
    backend.vault.delete(store.store_id, CredentialKind.PEY_API_KEY)
    ask(backend, store, "01JSOMETRANSACTION00000000")
    pey.calls.clear()

    backend.work(queues.CONFIRMATIONS)

    assert "confirmation dropped" in logged(caplog)
    assert pey.calls == []
    assert backend.waiting(queues.CONFIRMATIONS) == []
    assert backend.waiting(queues.CONFIRMATIONS, dead=True) == []


def test_a_payment_the_merchant_took_elsewhere_is_dropped_quietly(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, caplog: pytest.LogCaptureFixture
) -> None:
    with FakePeyClient(PEY_API_KEY, api=pey) as client:
        counter_sale = client.create_qr(
            amount=Decimal("80.00"), concept="Mostrador", expiration_seconds=360
        )
    payment = pey.pay_qr(counter_sale.id)
    backend.pey_webhook(store.store_id, payment_event(payment))

    backend.work(queues.CONFIRMATIONS)

    assert backend.waiting(queues.CONFIRMATIONS) == []
    assert backend.waiting(queues.NOTIFICATIONS) == []
    assert not any(record.levelname in ("WARNING", "ERROR") for record in caplog.records)


def test_nothing_secret_or_personal_reaches_the_logs_the_queue_or_the_table(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, caplog: pytest.LogCaptureFixture
) -> None:
    charge = backend.charge(store)
    payment = pey.pay_qr(qr_of(backend, charge))
    backend.pey_webhook(store.store_id, payment_event(payment))
    for _ in range(3):
        pey.fail_next(503, "SERVICE_UNAVAILABLE")
    backend.runner.run_once(queues.CONFIRMATIONS)
    backend.work(queues.CONFIRMATIONS)

    everything = (
        logged(caplog) + backend.everything_stored() + repr(backend.waiting(queues.NOTIFICATIONS))
    )
    assert "payment recorded" in everything
    assert PEY_API_KEY not in everything
    assert PAYER_CLABE not in everything
    # The payer's account as the fake reports it in a transaction.
    assert "000000000000000000" not in everything
    assert store.notify_secret.reveal() not in everything
