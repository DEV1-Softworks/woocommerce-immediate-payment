"""The notifier: a signed POST to the store's plugin, tried until the store takes it."""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from standardwebhooks import Webhook

from cobro_inmediato import queues
from cobro_inmediato.credentials import CredentialKind
from cobro_inmediato.handlers import notifier
from cobro_inmediato.secret import Secret
from pey_client import FakePeyApi
from tests.support import (
    PEY_API_KEY,
    SITE_URL,
    Backend,
    Clock,
    ConnectedStore,
    logged,
    payment_event,
)

PUBLIC_ADDRESS = "93.184.216.34"
NOTIFY_URL = f"{SITE_URL}/?rest_route=/cobro-inmediato/v1/notify"
BODY = {
    "type": "charge.paid",
    "charge_id": "ch_" + "a" * 32,
    "order_id": "1001",
    "order_key_hash": "ORDER-KEY-HASH",
    "status": "paid",
    "amount": "150.00",
}


@dataclass
class Site:
    """The store's WordPress, as far as the notifier can tell."""

    status: int = 200
    failure: Exception | None = None
    requests: list[httpx.Request] = field(default_factory=list)
    addresses: list[str] = field(default_factory=lambda: [PUBLIC_ADDRESS])
    resolved: list[str] = field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.failure is not None:
            raise self.failure
        headers = {"Location": "https://elsewhere.example/"} if self.status in (301, 302) else {}
        return httpx.Response(self.status, headers=headers, text="<html>whatever WordPress says")

    def getaddrinfo(self, host: str, *args: Any, **kwargs: Any) -> list[Any]:
        self.resolved.append(host)
        if not self.addresses:
            raise OSError("Name or service not known")
        return [(2, 1, 6, "", (address, 0)) for address in self.addresses]


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Site:
    site = Site()
    monkeypatch.setattr(notifier, "_transport", httpx.MockTransport(site.handle))
    monkeypatch.setattr("socket.getaddrinfo", site.getaddrinfo)
    # Retries come back at once.
    monkeypatch.setattr(queues, "FIRST_RETRY", queues.FIRST_RETRY * 0)
    return site


def notify(store_id: str, notification_id: str = "ch_x.paid", body: Any = None) -> None:
    queues.send(
        queues.NOTIFICATIONS, {"store_id": store_id, "id": notification_id, "body": body or BODY}
    )


def signature_of(request: httpx.Request, secret: Secret) -> str:
    """What the plugin computes to check a delivery."""
    return Webhook(secret.reveal()).sign(
        request.headers["webhook-id"],
        datetime.fromtimestamp(int(request.headers["webhook-timestamp"]), UTC),
        request.content,
    )


# --- Delivered ------------------------------------------------------------------------


def test_a_notification_is_posted_to_the_plugin_signed_with_the_store_s_notify_secret(
    backend: Backend, store: ConnectedStore, site: Site, clock: Clock
) -> None:
    notify(store.store_id, "ch_abc.paid")

    assert backend.work(queues.NOTIFICATIONS) == 1

    [request] = site.requests
    assert request.method == "POST"
    assert str(request.url) == NOTIFY_URL
    assert request.content == json.dumps(BODY, separators=(",", ":")).encode()
    assert request.headers["content-type"] == "application/json"
    assert request.headers["user-agent"] == "CobroInmediato-Notifier/1"
    assert request.headers["webhook-id"] == "ch_abc.paid"
    assert request.headers["webhook-timestamp"] == str(int(clock.now.timestamp()))
    assert request.headers["webhook-signature"] == signature_of(request, store.notify_secret)
    assert request.headers["webhook-signature"] != signature_of(request, store.store_secret)
    assert "authorization" not in request.headers
    assert site.resolved == ["tienda.example"]
    assert backend.waiting(queues.NOTIFICATIONS) == []


@pytest.mark.parametrize("status", [200, 201, 202, 204])
def test_any_2xx_ends_the_matter(
    backend: Backend, store: ConnectedStore, site: Site, status: int
) -> None:
    site.status = status
    notify(store.store_id)

    backend.work(queues.NOTIFICATIONS)

    assert len(site.requests) == 1
    assert backend.waiting(queues.NOTIFICATIONS) == []


def test_a_store_in_a_subdirectory_is_notified_under_its_path(backend: Backend, site: Site) -> None:
    answer = backend.connect(
        backend.directory.issue_onboarding_code().code, site_url="https://tienda.example/shop/"
    )
    notify(answer.json["store_id"])

    backend.work(queues.NOTIFICATIONS)

    [request] = site.requests
    assert str(request.url) == "https://tienda.example/shop/?rest_route=/cobro-inmediato/v1/notify"


def test_a_payment_reaches_the_store_from_pey_s_webhook_to_the_plugin(
    backend: Backend, store: ConnectedStore, pey: FakePeyApi, site: Site
) -> None:
    charge = backend.charge(store)
    stored = backend.items(f"CHARGE#{charge['charge_id']}")[0]
    payment = pey.pay_qr(stored["instruments"]["L"][0]["M"]["qr_id"]["S"])

    assert backend.pey_webhook(store.store_id, payment_event(payment)).status == 200
    backend.work(queues.CONFIRMATIONS)
    backend.work(queues.NOTIFICATIONS)

    [request] = site.requests
    told = json.loads(request.content)
    assert request.headers["webhook-id"] == f"{charge['charge_id']}.paid"
    assert told["type"] == "charge.paid"
    assert told["charge_id"] == charge["charge_id"]
    assert told["order_id"] == "1001"
    assert told["status"] == "paid"
    assert told["payment"]["transaction_id"] == payment.transaction_id
    assert request.headers["webhook-signature"] == signature_of(request, store.notify_secret)


def test_the_vector_the_plugin_s_tests_verify_is_what_the_notifier_sends(
    backend: Backend, store: ConnectedStore, site: Site, clock: Clock
) -> None:
    # The plugin checks its receiver against this file. If this test needs another vector,
    # the plugin needs it too (plugin/cobro-inmediato/tests/NotificationSignatureTest.php).
    vector = json.loads(
        (Path(__file__).parent.parent / "vectors" / "notification.json").read_text("utf-8")
    )
    backend.vault.put(store.store_id, CredentialKind.NOTIFY_SECRET, Secret(vector["notify_secret"]))
    clock.now = datetime.fromtimestamp(int(vector["headers"]["webhook-timestamp"]), UTC)
    notify(store.store_id, vector["headers"]["webhook-id"], json.loads(vector["body"]))

    backend.work(queues.NOTIFICATIONS)

    [request] = site.requests
    assert request.content == vector["body"].encode()
    assert {name: request.headers[name] for name in vector["headers"]} == vector["headers"]


def test_the_secret_is_read_for_each_delivery_so_a_rotation_takes_effect_at_once(
    backend: Backend, store: ConnectedStore, site: Site
) -> None:
    rotated = backend.request(
        "POST", f"/v1/stores/{store.store_id}/rotate-secret", signed_by=store
    ).json
    notify(store.store_id)

    backend.work(queues.NOTIFICATIONS)

    [request] = site.requests
    assert request.headers["webhook-signature"] == signature_of(
        request, Secret(rotated["notify_secret"])
    )
    assert request.headers["webhook-signature"] != signature_of(request, store.notify_secret)


# --- Not delivered: tried again -------------------------------------------------------


@pytest.mark.parametrize("status", [301, 302, 400, 401, 403, 404, 429, 500, 502, 503])
def test_any_other_answer_leaves_the_notification_on_the_queue(
    backend: Backend,
    store: ConnectedStore,
    site: Site,
    status: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    site.status = status
    notify(store.store_id)

    backend.runner.run_once(queues.NOTIFICATIONS)

    # One request: a redirect is not followed.
    assert len(site.requests) == 1
    assert f"the store answered {status}" in logged(caplog)
    assert len(backend.waiting(queues.NOTIFICATIONS)) == 1


@pytest.mark.parametrize(
    ("failure", "problem"),
    [
        (httpx.ConnectTimeout("timed out"), "nothing in time"),
        (httpx.ReadTimeout("timed out"), "nothing in time"),
        (httpx.ConnectError("connection refused"), "nothing (ConnectError)"),
        (httpx.RemoteProtocolError("server hung up"), "nothing (RemoteProtocolError)"),
    ],
)
def test_a_store_that_does_not_answer_is_tried_again(
    backend: Backend,
    store: ConnectedStore,
    site: Site,
    failure: Exception,
    problem: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    site.failure = failure
    notify(store.store_id)

    backend.runner.run_once(queues.NOTIFICATIONS)

    assert f"the store answered {problem}" in logged(caplog)
    assert len(backend.waiting(queues.NOTIFICATIONS)) == 1


def test_a_retry_is_the_same_notification_with_the_same_id_signed_anew(
    backend: Backend, store: ConnectedStore, site: Site, clock: Clock
) -> None:
    site.status = 503
    notify(store.store_id, "ch_abc.expired")
    backend.runner.run_once(queues.NOTIFICATIONS)

    site.status = 200
    clock.now = clock.now.replace(microsecond=0)
    clock.advance(queues.LONGEST_RETRY)
    backend.work(queues.NOTIFICATIONS)

    first, second = site.requests
    assert first.headers["webhook-id"] == second.headers["webhook-id"] == "ch_abc.expired"
    assert first.content == second.content
    assert int(second.headers["webhook-timestamp"]) - int(first.headers["webhook-timestamp"]) == 900
    assert second.headers["webhook-signature"] == signature_of(second, store.notify_secret)
    assert first.headers["webhook-signature"] != second.headers["webhook-signature"]
    assert backend.waiting(queues.NOTIFICATIONS) == []


def test_a_store_that_never_takes_it_ends_in_the_dead_letter_queue(
    backend: Backend, store: ConnectedStore, site: Site
) -> None:
    site.status = 500
    notify(store.store_id, "ch_abc.paid")

    for _ in range(30):
        backend.runner.run_once(queues.NOTIFICATIONS)

    assert len(site.requests) == 12
    assert backend.waiting(queues.NOTIFICATIONS) == []
    [dead] = backend.waiting(queues.NOTIFICATIONS, dead=True)
    assert dead["id"] == "ch_abc.paid"


def test_one_store_that_is_down_does_not_hold_back_the_others(
    backend: Backend, store: ConnectedStore, site: Site
) -> None:
    down = backend.connect(
        backend.directory.issue_onboarding_code().code, site_url="https://caida.example"
    ).json["store_id"]

    def handle(request: httpx.Request) -> httpx.Response:
        site.requests.append(request)
        return httpx.Response(503 if request.url.host == "caida.example" else 200)

    notifier._transport = httpx.MockTransport(handle)
    notify(down, "ch_down.paid")
    notify(store.store_id, "ch_up.paid")

    backend.runner.run_once(queues.NOTIFICATIONS)

    assert [message["id"] for message in backend.waiting(queues.NOTIFICATIONS)] == ["ch_down.paid"]


# --- Never sent -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "addresses",
    [
        ["10.0.0.5"],
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["192.168.1.20"],
        ["172.16.0.9"],
        ["::1"],
        ["fe80::1%eth0"],
        ["fd00::25"],
        ["0.0.0.0"],  # noqa: S104 - an address to refuse, not to bind
        [PUBLIC_ADDRESS, "10.0.0.5"],
        # Reserved for documentation: routed nowhere.
        ["203.0.113.80"],
    ],
)
def test_nothing_is_sent_to_an_address_that_is_not_public(
    backend: Backend,
    store: ConnectedStore,
    site: Site,
    addresses: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    site.addresses = addresses
    notify(store.store_id)

    backend.runner.run_once(queues.NOTIFICATIONS)

    assert site.requests == []
    assert "the store's host is not a public address" in logged(caplog)
    assert len(backend.waiting(queues.NOTIFICATIONS)) == 1


def test_a_host_that_does_not_resolve_is_tried_again(
    backend: Backend, store: ConnectedStore, site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    site.addresses = []
    notify(store.store_id)

    backend.runner.run_once(queues.NOTIFICATIONS)

    assert site.requests == []
    assert "the store's host does not resolve" in logged(caplog)
    assert len(backend.waiting(queues.NOTIFICATIONS)) == 1


def test_the_local_stack_may_notify_a_store_on_a_private_address_over_http(
    backend: Backend, site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALLOW_HTTP_STORE_URLS", "1")
    site.addresses = ["172.18.0.4"]
    local = backend.connect(
        backend.directory.issue_onboarding_code().code, site_url="http://wordpress"
    ).json["store_id"]
    notify(local)

    backend.work(queues.NOTIFICATIONS)

    [request] = site.requests
    assert str(request.url) == "http://wordpress/?rest_route=/cobro-inmediato/v1/notify"


def test_a_notification_for_a_store_that_is_gone_is_dropped(
    backend: Backend, store: ConnectedStore, site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    notify("st_ffffffffffffffffffffffff")
    backend.dynamodb.update_item(
        TableName="cobro-inmediato-test",
        Key={"pk": {"S": f"STORE#{store.store_id}"}, "sk": {"S": "STORE"}},
        UpdateExpression="SET #status = :suspended",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":suspended": {"S": "suspended"}},
    )
    notify(store.store_id)

    assert backend.work(queues.NOTIFICATIONS) == 2

    assert site.requests == []
    assert logged(caplog).count("notification dropped") >= 2
    assert backend.waiting(queues.NOTIFICATIONS) == []
    assert backend.waiting(queues.NOTIFICATIONS, dead=True) == []


def test_a_store_without_a_notify_secret_gets_nothing_unsigned(
    backend: Backend, store: ConnectedStore, site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    backend.vault.delete(store.store_id, CredentialKind.NOTIFY_SECRET)
    notify(store.store_id)

    backend.work(queues.NOTIFICATIONS)

    assert site.requests == []
    assert "no notify secret" in logged(caplog)
    assert any(record.levelname == "ERROR" for record in caplog.records)
    assert backend.waiting(queues.NOTIFICATIONS) == []


@pytest.mark.parametrize(
    "message",
    [
        {"store_id": "st_0123456789abcdef01234567", "id": "ch_x.paid"},
        {"store_id": "st_0123456789abcdef01234567", "id": "ch_x.paid", "body": "text"},
        {"store_id": "st_0123456789abcdef01234567", "id": "has spaces", "body": {}},
        {"store_id": "st_0123456789abcdef01234567", "id": "x" * 201, "body": {}},
        {"store_id": "https://evil.example", "id": "ch_x.paid", "body": {}},
        {"id": "ch_x.paid", "body": {}},
    ],
)
def test_a_malformed_message_is_a_defect_and_sends_nothing(
    backend: Backend, site: Site, message: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    queues.send(queues.NOTIFICATIONS, message)

    backend.runner.run_once(queues.NOTIFICATIONS)

    assert site.requests == []
    assert "defect: TypeError" in logged(caplog)


# --- What is kept quiet -----------------------------------------------------------------


def test_neither_the_secret_nor_the_signature_nor_the_content_reaches_the_logs(
    backend: Backend, store: ConnectedStore, site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    site.status = 500
    notify(store.store_id)
    backend.runner.run_once(queues.NOTIFICATIONS)
    site.status = 200
    backend.work(queues.NOTIFICATIONS)

    text = logged(caplog)
    assert "notification delivered" in text
    assert store.notify_secret.reveal() not in text
    assert store.notify_secret.reveal().removeprefix("whsec_") not in text
    for request in site.requests:
        assert request.headers["webhook-signature"] not in text
    assert "ORDER-KEY-HASH" not in text
    assert "whatever WordPress says" not in text
    assert PEY_API_KEY not in text
