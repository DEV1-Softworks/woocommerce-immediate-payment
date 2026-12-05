"""The payment simulator plays the payer and Pey; the backend still has to do the rest."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from cobro_inmediato import queues
from cobro_inmediato.credentials import CredentialKind
from cobro_inmediato.handlers import confirmer, sweeper
from local_adapter.fake_pey import PAYMENTS_PATH, STATUS_PATH, install_payment_simulator
from pey_client import FakePeyApi, FakePeyClient
from tests.support import (
    PEY_API_KEY,
    PEY_WEBHOOK_SECRET,
    Answer,
    Backend,
    ConnectedStore,
    logged,
)


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retries come back at once, and the Pey client does not sleep between its own."""
    monkeypatch.setattr(queues, "FIRST_RETRY", queues.FIRST_RETRY * 0)
    for handler in (confirmer, sweeper):
        monkeypatch.setattr(
            handler, "create_pey_client", lambda key: FakePeyClient(key, sleep=lambda _: None)
        )


@pytest.fixture
def simulated(backend: Backend) -> Backend:
    """The backend with the simulator's paths, as the local adapter starts it in fake mode."""
    assert install_payment_simulator(backend.api) is True
    return backend


def pay(backend: Backend, **request: Any) -> Answer:
    return backend.request("POST", PAYMENTS_PATH, body={"order_id": "1001", **request})


def deliveries(backend: Backend, store: ConnectedStore) -> list[dict[str, Any]]:
    found = backend.dynamodb.scan(TableName="cobro-inmediato-test")["Items"]
    return [item for item in found if item["pk"]["S"].startswith(f"WEBHOOK#{store.store_id}#")]


def test_paying_an_order_ends_with_its_charge_paid_by_the_backend_itself(
    simulated: Backend, store: ConnectedStore
) -> None:
    charge = simulated.charge(store)

    answer = pay(simulated)

    assert answer.status == 200
    paid = answer.json
    assert paid["webhooks"] == [200]
    assert (paid["store_id"], paid["charge_id"]) == (store.store_id, charge["charge_id"])
    assert (paid["method"], paid["amount"], paid["charge_amount"]) == ("qr", "150.00", "150.00")
    assert paid["charge_status"] == "pending"
    # The simulator paid at Pey and sent a webhook. It did not touch the charge.
    assert simulated.show(store, charge["charge_id"])["status"] == "pending"

    assert simulated.work(queues.CONFIRMATIONS) == 1

    shown = simulated.show(store, charge["charge_id"])
    assert (shown["status"], shown["transaction_id"]) == ("paid", paid["transaction_id"])
    assert [message["id"] for message in simulated.waiting(queues.NOTIFICATIONS)] == [
        f"{charge['charge_id']}.paid"
    ]


def test_the_same_webhook_delivered_twice_is_taken_once(
    simulated: Backend, store: ConnectedStore
) -> None:
    charge = simulated.charge(store)

    answer = pay(simulated, webhooks=2)

    # Pey gets a 200 both times, and one delivery is on record with one piece of work.
    assert answer.json["webhooks"] == [200, 200]
    assert len(deliveries(simulated, store)) == 1
    assert simulated.work(queues.CONFIRMATIONS) == 1
    assert simulated.show(store, charge["charge_id"])["status"] == "paid"
    assert len(simulated.waiting(queues.NOTIFICATIONS)) == 1
    assert len(simulated.items(f"CHARGE#{charge['charge_id']}")) == 2  # the charge, one payment


def test_a_payment_whose_webhook_is_lost_is_found_by_the_sweeper(
    simulated: Backend, store: ConnectedStore
) -> None:
    charge = simulated.charge(store)

    answer = pay(simulated, webhooks=0)

    assert answer.json["webhooks"] == []
    assert deliveries(simulated, store) == []
    assert simulated.waiting(queues.CONFIRMATIONS) == []
    assert simulated.show(store, charge["charge_id"])["status"] == "pending"
    assert simulated.run("sweeper") == {"paid": 1}
    assert simulated.show(store, charge["charge_id"])["status"] == "paid"


def test_another_amount_is_paid_at_pey_and_refused_by_the_backend(
    simulated: Backend, store: ConnectedStore
) -> None:
    charge = simulated.charge(store)

    answer = pay(simulated, amount="149.00")

    assert (answer.json["amount"], answer.json["charge_amount"]) == ("149.00", "150.00")
    simulated.work(queues.CONFIRMATIONS)
    assert simulated.show(store, charge["charge_id"])["status"] == "amount_mismatch"


def test_a_qr_can_be_paid_again_and_the_second_payment_changes_nothing(
    simulated: Backend, store: ConnectedStore
) -> None:
    charge = simulated.charge(store)
    first = pay(simulated).json
    simulated.work(queues.CONFIRMATIONS)

    second = pay(simulated)

    assert second.status == 200
    assert second.json["charge_status"] == "paid"
    assert second.json["transaction_id"] != first["transaction_id"]
    simulated.work(queues.CONFIRMATIONS)
    shown = simulated.show(store, charge["charge_id"])
    assert (shown["status"], shown["transaction_id"]) == ("paid", first["transaction_id"])


@pytest.mark.parametrize("method", ["push", "link"])
def test_the_request_to_a_phone_and_the_link_are_paid_the_same_way(
    simulated: Backend, store: ConnectedStore, method: str
) -> None:
    charge = simulated.charge(store, method)

    answer = pay(simulated)

    assert (answer.status, answer.json["method"]) == (200, method)
    assert simulated.work(queues.CONFIRMATIONS) == 1
    assert simulated.show(store, charge["charge_id"])["status"] == "paid"


def test_what_the_buyer_switched_to_is_what_gets_paid(
    simulated: Backend, store: ConnectedStore
) -> None:
    charge = simulated.charge(store)
    simulated.switch(store, charge["charge_id"], "push")

    assert pay(simulated).json["method"] == "push"


def test_only_a_qr_takes_another_amount_and_nothing_is_paid_when_it_is_refused(
    simulated: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    simulated.charge(store, "push")

    answer = pay(simulated, amount="1.00")

    assert (answer.status, answer.error_code) == (400, "amount_not_adjustable")
    assert simulated.waiting(queues.CONFIRMATIONS) == []
    # The request is still there to be paid.
    assert pay(simulated).status == 200


def test_an_order_nobody_charged_cannot_be_paid(simulated: Backend, store: ConnectedStore) -> None:
    simulated.charge(store)

    answer = pay(simulated, order_id="4242")

    assert (answer.status, answer.error_code) == (404, "no_charge")
    assert pay(simulated, order_id=1001).status == 200  # a number is as good as its text


def test_an_order_number_two_stores_share_needs_the_store(
    simulated: Backend, store: ConnectedStore
) -> None:
    other = simulated.connected_store()
    simulated.charge(store)
    theirs = simulated.charge(other)

    answer = pay(simulated)

    assert (answer.status, answer.error_code) == (409, "several_stores")
    assert store.store_id in answer.json["error"]["message"]
    assert other.store_id in answer.json["error"]["message"]
    chosen = pay(simulated, store_id=other.store_id)
    assert (chosen.status, chosen.json["charge_id"]) == (200, theirs["charge_id"])


def test_what_pey_would_not_take_is_not_paid(
    simulated: Backend, store: ConnectedStore, pey: FakePeyApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    simulated.charge(store)
    monkeypatch.setattr(pey, "_now", lambda: datetime.now(UTC) + timedelta(minutes=7))

    answer = pay(simulated)

    assert (answer.status, answer.error_code) == (409, "not_payable")
    assert "expired" in answer.json["error"]["message"]
    assert simulated.waiting(queues.CONFIRMATIONS) == []


def test_a_charge_with_nothing_to_show_the_buyer_has_nothing_to_pay(
    simulated: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    # Pey refuses the QR, so the charge exists and holds nothing a buyer could pay.
    pey.fail_next(400, "INVALID_STATE")
    assert simulated.charge(store)["method"] is None

    answer = pay(simulated)

    assert (answer.status, answer.error_code) == (409, "nothing_to_pay")


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"[]",
        b"{}",
        b'{"order_id": ""}',
        b'{"order_id": true}',
        b'{"order_id": "1001", "extra": 1}',
        b'{"order_id": "1001", "store_id": "st_nope"}',
        b'{"order_id": "1001", "webhooks": 6}',
        b'{"order_id": "1001", "webhooks": -1}',
        b'{"order_id": "1001", "webhooks": true}',
        b'{"order_id": "1001", "webhooks": "2"}',
        b'{"order_id": "1001", "amount": 149}',
        b'{"order_id": "1001", "amount": "0"}',
        b'{"order_id": "1001", "amount": "1.005"}',
        b'{"order_id": "1001", "amount": "NaN"}',
        b'{"order_id": "1001", "amount": "mucho"}',
        b'{"order_id": "' + b"1" * 65 + b'"}',
        b'{"order_id": "1001", "pad": "' + b" " * 4096 + b'"}',
    ],
)
def test_a_request_it_cannot_understand_pays_nothing(
    simulated: Backend, store: ConnectedStore, pey: FakePeyApi, body: bytes
) -> None:
    simulated.charge(store)
    pey.calls.clear()

    answer = simulated.request("POST", PAYMENTS_PATH, body=body)

    assert (answer.status, answer.error_code) == (400, "invalid_request")
    assert pey.calls == []
    assert simulated.waiting(queues.CONFIRMATIONS) == []


@pytest.mark.parametrize("content_type", ["text/plain", "application/x-www-form-urlencoded", ""])
def test_what_a_web_page_could_post_from_a_browser_pays_nothing(
    simulated: Backend, store: ConnectedStore, pey: FakePeyApi, content_type: str
) -> None:
    simulated.charge(store)
    pey.calls.clear()

    answer = simulated.request(
        "POST",
        PAYMENTS_PATH,
        body={"order_id": "1001"},
        headers={"Content-Type": content_type},
    )

    assert (answer.status, answer.error_code) == (415, "not_json")
    assert pey.calls == []
    assert pay(simulated, webhooks=0).status == 200


def test_a_store_without_a_webhook_secret_is_paid_and_told_why_no_webhook_went(
    simulated: Backend, store: ConnectedStore
) -> None:
    simulated.charge(store)
    simulated.vault.delete(store.store_id, CredentialKind.PEY_WEBHOOK_SECRET)

    answer = pay(simulated)

    assert (answer.status, answer.error_code) == (409, "no_webhook_secret")


def test_neither_pey_credential_reaches_the_answer_or_the_logs(
    simulated: Backend, store: ConnectedStore, caplog: pytest.LogCaptureFixture
) -> None:
    simulated.charge(store)
    caplog.set_level("DEBUG")

    answer = pay(simulated, webhooks=2)
    simulated.work(queues.CONFIRMATIONS)

    said = answer.body.decode() + logged(caplog)
    assert "Simulated a qr payment" in said
    for secret in (PEY_API_KEY, PEY_WEBHOOK_SECRET, PEY_WEBHOOK_SECRET.removeprefix("whsec_")):
        assert secret not in said


def test_it_says_which_pey_is_answering(simulated: Backend) -> None:
    answer = simulated.request("GET", STATUS_PATH)

    assert (answer.status, answer.json) == (200, {"pey_mode": "fake"})


def test_with_the_real_pey_the_paths_do_not_exist(
    backend: Backend, store: ConnectedStore, monkeypatch: pytest.MonkeyPatch, pey: FakePeyApi
) -> None:
    backend.charge(store)
    pey.calls.clear()
    monkeypatch.setenv("PEY_MODE", "live")

    assert install_payment_simulator(backend.api) is False

    for method, path in (("GET", STATUS_PATH), ("POST", PAYMENTS_PATH)):
        answer = backend.request(method, path, body={"order_id": "1001"})
        assert (answer.status, json.loads(answer.body)) == (404, {"message": "Not Found"})
    assert pey.calls == []
