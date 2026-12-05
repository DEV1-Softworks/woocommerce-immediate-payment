"""The sweeper: every open charge is reviewed, and none is expired without asking Pey."""

from datetime import timedelta
from typing import Any

import pytest

from cobro_inmediato import queues
from cobro_inmediato.charges import INSTRUMENT_LIFETIME
from cobro_inmediato.confirmation import EXPIRY_GRACE, GIVE_UP_AFTER, Confirmation
from cobro_inmediato.credentials import CredentialKind
from cobro_inmediato.handlers import sweeper
from cobro_inmediato.secret import Secret
from local_adapter.server import local_context
from pey_client import FakePeyApi, FakePeyClient
from tests.support import PEY_API_KEY, Backend, Clock, ConnectedStore, logged

EXPIRED_AFTER = INSTRUMENT_LIFETIME + EXPIRY_GRACE


@pytest.fixture(autouse=True)
def _impatient_pey(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Pey client does not sleep between its own retries."""
    monkeypatch.setattr(
        sweeper, "create_pey_client", lambda key: FakePeyClient(key, sleep=lambda _: None)
    )


def qr_of(backend: Backend, charge: dict[str, Any]) -> str:
    stored = backend.items(f"CHARGE#{charge['charge_id']}")[0]
    return str(stored["instruments"]["L"][0]["M"]["qr_id"]["S"])


def status(backend: Backend, charge: dict[str, Any]) -> str:
    return str(backend.items(f"CHARGE#{charge['charge_id']}")[0]["status"]["S"])


def notified(backend: Backend) -> list[str]:
    return sorted(message["id"] for message in backend.waiting(queues.NOTIFICATIONS))


def gets(pey: FakePeyApi) -> list[str]:
    return [call for call in pey.calls if call.startswith("GET")]


def test_with_no_open_charge_there_is_nothing_to_do(backend: Backend, pey: FakePeyApi) -> None:
    assert backend.run("sweeper") == {}
    assert pey.calls == []


def test_a_payment_whose_webhook_never_came_is_found_within_a_run(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi
) -> None:
    charge = backend.charge(store)
    payment = pey.pay_qr(qr_of(backend, charge))

    assert backend.run("sweeper") == {"paid": 1}

    shown = backend.show(store, charge["charge_id"])
    assert (shown["status"], shown["transaction_id"]) == ("paid", payment.transaction_id)
    assert notified(backend) == [f"{charge['charge_id']}.paid"]
    # A paid charge is out of the sweeper's sight.
    pey.calls.clear()
    assert backend.run("sweeper") == {}
    assert pey.calls == []


def test_an_unpaid_charge_is_left_alone_until_its_time_and_then_expired(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock
) -> None:
    charge = backend.charge(store)

    assert backend.run("sweeper") == {"pending": 1}
    clock.advance(EXPIRED_AFTER - timedelta(seconds=1))
    assert backend.run("sweeper") == {"pending": 1}
    assert notified(backend) == []

    clock.advance(timedelta(seconds=1))
    pey.calls.clear()
    assert backend.run("sweeper") == {"expired": 1}

    assert gets(pey) == [f"GET /transaction/codi/qr/{qr_of(backend, charge)}"]
    shown = backend.show(store, charge["charge_id"])
    assert shown["status"] == "expired"
    assert shown["closed_at"] == clock.now.isoformat(timespec="seconds")
    assert "transaction_id" not in shown
    assert notified(backend) == [f"{charge['charge_id']}.expired"]
    assert backend.run("sweeper") == {}


def test_an_expired_charge_is_discarded_for_good(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock
) -> None:
    charge = backend.charge(store)
    clock.advance(EXPIRED_AFTER)
    backend.run("sweeper")
    pey.calls.clear()

    # The order still has its one charge, it takes no new way to pay...
    again = backend.charge(store)
    assert (again["charge_id"], again["status"]) == (charge["charge_id"], "expired")
    switch = backend.request(
        "POST",
        f"/v1/charges/{charge['charge_id']}/switch-method",
        body={"method": "push", "phone": "5512345678"},
        signed_by=store,
    )
    assert (switch.status, switch.error_code) == (409, "charge_closed")
    assert [call for call in pey.calls if call.startswith("POST")] == []

    # ...and a payment that still arrives does not pay it.
    payment = pey.pay_qr(qr_of(backend, charge))
    queues.send(
        queues.CONFIRMATIONS,
        {"kind": "transaction", "store_id": store.store_id, "id": payment.transaction_id},
    )
    backend.work(queues.CONFIRMATIONS)

    assert status(backend, charge) == "expired"
    assert notified(backend) == [
        f"{charge['charge_id']}.expired",
        f"{charge['charge_id']}.extra_payment.{payment.transaction_id}",
    ]


def test_no_charge_is_expired_while_pey_does_not_answer(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    charge = backend.charge(store)
    paid = pey.pay_qr(qr_of(backend, charge))
    clock.advance(EXPIRED_AFTER + timedelta(hours=1))
    for _ in range(3):
        pey.fail_next(503, "SERVICE_UNAVAILABLE")

    assert backend.run("sweeper") == {"unverified": 1}

    assert status(backend, charge) == "pending"
    assert notified(backend) == []
    assert "charge not reviewed" in logged(caplog)

    # Pey is back: the payment made in time is found, an hour late.
    assert backend.run("sweeper") == {"paid": 1}
    assert backend.show(store, charge["charge_id"])["transaction_id"] == paid.transaction_id


def test_a_store_whose_key_pey_rejects_is_left_and_the_others_are_swept(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock
) -> None:
    broken = backend.connected_store()
    charges_of_broken = [backend.charge(broken, order_id=str(n)) for n in range(3)]
    mine = backend.charge(store)
    backend.vault.put(
        broken.store_id, CredentialKind.PEY_API_KEY, Secret("invalid-key-the-merchant-revoked")
    )
    clock.advance(EXPIRED_AFTER)
    pey.calls.clear()

    result = backend.run("sweeper")

    assert result == {"unverified": 3, "expired": 1}
    # One call was enough to know the key is refused.
    assert len([call for call in gets(pey) if "codi/qr" in call]) == 2
    assert status(backend, mine) == "expired"
    assert {status(backend, charge) for charge in charges_of_broken} == {"pending"}


def test_a_rate_limited_store_is_left_for_the_next_run(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock
) -> None:
    for number in range(3):
        backend.charge(store, order_id=str(number))
    clock.advance(EXPIRED_AFTER)
    pey.calls.clear()
    for _ in range(3):
        pey.fail_next(429, "CALL_LIMIT_REACHED")

    assert backend.run("sweeper") == {"unverified": 3}
    assert len(gets(pey)) == 3

    assert backend.run("sweeper") == {"expired": 3}


def test_one_charge_pey_fails_on_does_not_stop_the_others_of_its_store(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock
) -> None:
    for number in range(3):
        backend.charge(store, order_id=str(number))
    clock.advance(EXPIRED_AFTER)
    for _ in range(3):
        pey.fail_next(500, "INTERNAL_ERROR")

    assert backend.run("sweeper") == {"unverified": 1, "expired": 2}


def test_a_store_that_keeps_failing_is_left_after_three_charges_in_a_row(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock
) -> None:
    for number in range(5):
        backend.charge(store, order_id=str(number))
    clock.advance(EXPIRED_AFTER)
    pey.calls.clear()
    for _ in range(50):
        pey.fail_next(500, "INTERNAL_ERROR")

    assert backend.run("sweeper") == {"unverified": 5}
    assert len(gets(pey)) == 9


def test_a_store_without_a_key_has_its_charges_expired_only_after_a_day(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    charge = backend.charge(store)
    backend.vault.delete(store.store_id, CredentialKind.PEY_API_KEY)
    pey.calls.clear()

    clock.advance(INSTRUMENT_LIFETIME + GIVE_UP_AFTER - timedelta(seconds=1))
    assert backend.run("sweeper") == {"unverified": 1}
    assert status(backend, charge) == "pending"
    assert "store left for the next run" in logged(caplog)

    clock.advance(timedelta(seconds=1))
    assert backend.run("sweeper") == {"unverified": 1, "given_up": 1}

    assert pey.calls == []
    assert status(backend, charge) == "expired"
    [message] = backend.waiting(queues.NOTIFICATIONS)
    assert message["body"]["type"] == "charge.expired"
    assert message["body"]["reason"] == "unverified"
    assert "charge expired without an answer from pey" in logged(caplog)


def test_each_store_is_asked_with_its_own_key_decrypted_once(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = backend.connected_store()
    for number in range(3):
        backend.charge(store, order_id=f"a{number}")
        backend.charge(other, order_id=f"b{number}")
    decrypted: list[tuple[str, str]] = []
    get = backend.vault.get

    def counting(store_id: str, kind: CredentialKind) -> Secret:
        decrypted.append((store_id, kind.value))
        return get(store_id, kind)

    monkeypatch.setattr(backend.vault, "get", counting)

    assert backend.run("sweeper") == {"pending": 6}

    assert sorted(decrypted) == sorted(
        [(store.store_id, "pey_api_key"), (other.store_id, "pey_api_key")]
    )


def test_with_little_time_left_the_rest_waits_for_the_next_run(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, clock: Clock
) -> None:
    for number in range(3):
        backend.charge(store, order_id=str(number))
    clock.advance(EXPIRED_AFTER)
    pey.calls.clear()

    handler = backend.api.handler_for("sweeper")
    result = handler({}, local_context("sweeper", timeout_seconds=10))

    assert result == {"out_of_time": 3}
    assert pey.calls == []


def test_only_so_many_charges_are_looked_at_in_one_run_oldest_first(
    backend: Backend, store: ConnectedStore, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sweeper, "MAX_CHARGES", 2)
    first = backend.charge(store, order_id="1")
    clock.advance(timedelta(seconds=10))
    second = backend.charge(store, order_id="2")
    clock.advance(timedelta(seconds=10))
    third = backend.charge(store, order_id="3")
    clock.advance(EXPIRED_AFTER - timedelta(seconds=10))

    assert backend.run("sweeper") == {"expired": 2}
    assert [status(backend, c) for c in (first, second, third)] == [
        "expired",
        "expired",
        "pending",
    ]


def test_two_runs_at_once_expire_a_charge_and_notify_once(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    charge = backend.charge(store)
    clock.advance(EXPIRED_AFTER)
    review = Confirmation.review
    nested: list[dict[str, int]] = []

    def racing(self: Confirmation, charge: Any, *, now: Any) -> str:
        if not nested:
            # While this run is about to review the charge, another run does all of it.
            nested.append({})
            nested[0] = backend.run("sweeper")
        return review(self, charge, now=now)

    monkeypatch.setattr(Confirmation, "review", racing)

    outer = backend.run("sweeper")

    assert nested == [{"expired": 1}]
    assert outer == {"expired": 1}
    assert notified(backend) == [f"{charge['charge_id']}.expired"]


def test_the_key_never_reaches_the_logs(
    backend: Backend,
    store: ConnectedStore,
    pey: FakePeyApi,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    backend.charge(store)
    clock.advance(EXPIRED_AFTER)
    for _ in range(3):
        pey.fail_next(503, "SERVICE_UNAVAILABLE")
    backend.run("sweeper")
    backend.run("sweeper")

    text = logged(caplog)
    assert "sweep done" in text
    assert "charge expired" in text
    assert PEY_API_KEY not in text
