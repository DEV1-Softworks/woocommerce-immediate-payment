"""``make simulate-payment``: what a developer reads after paying an order from a terminal."""

from typing import Any

import httpx
import pytest

from cobro_inmediato import queues
from cobro_inmediato.handlers import confirmer
from local_adapter import simulate_payment
from local_adapter.events import HttpRequest
from local_adapter.fake_pey import install_payment_simulator
from pey_client import FakePeyClient
from tests.support import PEY_API_KEY, PEY_WEBHOOK_SECRET, Backend, ConnectedStore


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(queues, "FIRST_RETRY", queues.FIRST_RETRY * 0)
    monkeypatch.setattr(
        confirmer, "create_pey_client", lambda key: FakePeyClient(key, sleep=lambda _: None)
    )


@pytest.fixture
def local(backend: Backend, monkeypatch: pytest.MonkeyPatch) -> Backend:
    """The command's HTTP request lands on this backend, whose queues are then worked off."""
    install_payment_simulator(backend.api)

    def post(url: str, *, json: dict[str, Any], timeout: float) -> httpx.Response:
        assert url == "http://localhost:8787/_fake-pey/payments"
        answer = backend.api.handle(
            HttpRequest(
                method="POST",
                path=httpx.URL(url).path,
                query_string="",
                headers=(("Content-Type", "application/json"),),
                body=httpx.Request("POST", url, json=json).content,
                source_ip="127.0.0.1",
            )
        )
        backend.work(queues.CONFIRMATIONS)
        return httpx.Response(answer.status, content=answer.body)

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.delenv("LOCAL_API_PORT", raising=False)
    return backend


def run(*arguments: str) -> int:
    return simulate_payment.main([*arguments, "--wait", "0"])


def test_it_pays_the_order_and_says_what_the_backend_decided(
    local: Backend, store: ConnectedStore, capsys: pytest.CaptureFixture[str]
) -> None:
    charge = local.charge(store)

    assert run("--order", "1001") == 0

    said = capsys.readouterr().out.splitlines()
    assert said[0].startswith("Paid $150.00 MXN for order 1001 with its QR (transaction ")
    assert said[1] == "Pey's webhook was delivered once: 200"
    assert said[2] == "The backend asked Pey and the charge is now: paid."
    assert local.show(store, charge["charge_id"])["status"] == "paid"
    assert PEY_API_KEY not in "".join(said)
    assert PEY_WEBHOOK_SECRET not in "".join(said)


def test_a_repeated_webhook_and_another_amount_are_one_flag_each(
    local: Backend, store: ConnectedStore, capsys: pytest.CaptureFixture[str]
) -> None:
    local.charge(store)

    assert run("--order", "1001", "--amount", "149.00", "--webhooks", "2") == 0

    said = capsys.readouterr().out
    assert "Paid $149.00 MXN" in said
    assert "delivered 2 times, with the same id: 200, 200" in said
    assert "the charge is now: amount_mismatch." in said


def test_a_lost_webhook_is_explained_instead_of_waited_for(
    local: Backend, store: ConnectedStore, capsys: pytest.CaptureFixture[str]
) -> None:
    charge = local.charge(store)

    assert run("--order", "1001", "--webhooks", "0", "--store", store.store_id) == 0

    assert "No webhook was delivered" in capsys.readouterr().out
    assert local.show(store, charge["charge_id"])["status"] == "pending"


def test_a_second_payment_of_a_paid_charge_is_called_what_it_is(
    local: Backend, store: ConnectedStore, capsys: pytest.CaptureFixture[str]
) -> None:
    local.charge(store)
    run("--order", "1001")
    capsys.readouterr()

    assert run("--order", "1001") == 0

    assert "The charge was already paid: this payment is one more" in capsys.readouterr().out


def test_a_refusal_is_shown_in_its_own_words(
    local: Backend, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run("--order", "4242") == 1

    assert capsys.readouterr().out.startswith("No charge was created for this order.")


def test_a_charge_that_stays_pending_is_a_failure(
    local: Backend,
    store: ConnectedStore,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local.charge(store)
    monkeypatch.setattr(simulate_payment, "_settled", lambda charge_id, within_seconds: "pending")

    assert run("--order", "1001") == 1

    assert "still pending after 0 s" in capsys.readouterr().out


def test_with_the_real_pey_it_says_so_and_pays_nothing(
    backend: Backend, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, **_: httpx.Response(404, json={"message": "Not Found"}),
    )

    assert run("--order", "1001") == 1

    assert "talks to the real Pey" in capsys.readouterr().out


def test_a_backend_that_is_not_running_is_said_plainly(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(url: str, **_: Any) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx, "post", refuse)

    assert run("--order", "1001") == 1

    assert capsys.readouterr().out.startswith("The local backend does not answer.")


def test_the_order_is_required() -> None:
    with pytest.raises(SystemExit):
        simulate_payment.main([])
