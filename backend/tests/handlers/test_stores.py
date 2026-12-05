"""Connecting a store and the routes a connected store calls, through the local API.

Every signed request here goes through the real authorizer first, as it does in AWS.
"""

import base64
import json
import logging
from typing import Any

import pytest
from botocore.exceptions import ClientError

from cobro_inmediato.credentials import CredentialKind
from cobro_inmediato.secret import Secret
from cobro_inmediato.store_auth import STORE_ID, is_signing_secret, sign_request
from pey_client.fake import default_fake_api
from tests.support import (
    HOST,
    PEY_API_KEY,
    PEY_WEBHOOK_SECRET,
    SITE_URL,
    TABLE_NAME,
    Backend,
    ConnectedStore,
)

OTHER_WEBHOOK_SECRET = "whsec_QW5vdGhlciBQZXkgd2ViaG9vayBzZWNyZXQ="  # gitleaks:allow


def everything_logged(caplog: pytest.LogCaptureFixture) -> str:
    return caplog.text + "".join(repr(vars(record)) for record in caplog.records)


def every_form_of(secret: str) -> tuple[str, ...]:
    encoded = base64.b64encode(secret.encode()).decode()
    return (secret, encoded, encoded.rstrip("="))


# --- Connect ------------------------------------------------------------------------


def test_connecting_returns_the_store_and_its_two_secrets(backend: Backend) -> None:
    issued = backend.directory.issue_onboarding_code()

    answer = backend.connect(issued.code)

    assert answer.status == 201
    assert answer.headers["cache-control"] == "no-store"
    assert set(answer.json) == {"store_id", "store_secret", "notify_secret", "pey_webhook_url"}
    assert answer.json["store_id"] == issued.store_id
    assert is_signing_secret(answer.json["store_secret"])
    assert is_signing_secret(answer.json["notify_secret"])
    assert answer.json["store_secret"] != answer.json["notify_secret"]
    assert answer.json["pey_webhook_url"] == f"https://{HOST}/v1/pey/webhooks/{issued.store_id}"


def test_connecting_stores_all_four_credentials_encrypted(backend: Backend) -> None:
    issued = backend.directory.issue_onboarding_code()
    answer = backend.connect(issued.code)

    expected = {
        CredentialKind.PEY_API_KEY: PEY_API_KEY,
        CredentialKind.PEY_WEBHOOK_SECRET: PEY_WEBHOOK_SECRET,
        CredentialKind.STORE_SECRET: answer.json["store_secret"],
        CredentialKind.NOTIFY_SECRET: answer.json["notify_secret"],
    }
    for kind, value in expected.items():
        assert backend.vault.get(issued.store_id, kind).reveal() == value
    stored = backend.everything_stored()
    for value in (*expected.values(), issued.code.reveal(), issued.code.reveal().split(".")[1]):
        for form in every_form_of(value):
            assert form not in stored
    store = backend.directory.get_store(issued.store_id)
    assert store is not None
    assert (store.status, store.site_url) == ("active", SITE_URL)


def test_the_api_key_is_checked_with_pey_before_anything_is_stored(backend: Backend) -> None:
    issued = backend.directory.issue_onboarding_code()

    answer = backend.connect(issued.code, pey_api_key="invalid-key-that-pey-rejects")

    assert (answer.status, answer.error_code) == (422, "pey_key_rejected")
    assert backend.items(f"STORE#{issued.store_id}") == []
    # The code survives a mistyped key: the administrator can try again.
    assert backend.connect(issued.code).status == 201
    assert default_fake_api().calls == ["GET /transaction/api-key"] * 2


@pytest.mark.parametrize(
    ("status", "error_type", "expected_status", "retry_after"),
    [
        (500, "INTERNAL_ERROR", 502, None),
        (503, "SERVICE_UNAVAILABLE", 502, None),
        (429, "CALL_LIMIT_REACHED", 503, "60"),
    ],
)
def test_when_pey_cannot_check_the_key_the_code_is_kept(
    backend: Backend, status: int, error_type: str, expected_status: int, retry_after: str | None
) -> None:
    issued = backend.directory.issue_onboarding_code()
    # A GET is tried three times before the client gives up.
    for _ in range(3):
        default_fake_api().fail_next(status, error_type)

    answer = backend.connect(issued.code)

    assert (answer.status, answer.error_code) == (expected_status, "pey_unavailable")
    assert answer.headers.get("retry-after") == retry_after
    assert backend.items(f"STORE#{issued.store_id}") == []
    default_fake_api().reset()
    assert backend.connect(issued.code).status == 201


def test_a_code_works_once(backend: Backend) -> None:
    issued = backend.directory.issue_onboarding_code()
    first = backend.connect(issued.code)

    second = backend.connect(issued.code, site_url="https://attacker.example")

    assert first.status == 201
    assert (second.status, second.error_code) == (403, "invalid_onboarding_code")
    store = backend.directory.get_store(issued.store_id)
    assert store is not None
    assert store.site_url == SITE_URL
    assert (
        backend.vault.get(issued.store_id, CredentialKind.STORE_SECRET).reveal()
        == first.json["store_secret"]
    )


def test_every_bad_code_gets_the_same_answer_and_never_reaches_pey(backend: Backend) -> None:
    issued = backend.directory.issue_onboarding_code()
    store_id, secret = issued.code.reveal().split(".")
    answers = [
        backend.connect(Secret(candidate))
        for candidate in (
            f"{store_id}.{'A' * 43}",
            f"st_{'0' * 24}.{secret}",
            "not-a-code",
            secret,
        )
    ]

    assert {(answer.status, answer.body) for answer in answers} == {
        (403, answers[0].body),
    }
    assert answers[0].error_code == "invalid_onboarding_code"
    assert default_fake_api().calls == []


def test_reconnecting_replaces_every_credential_and_the_old_secret_stops_working(
    backend: Backend,
) -> None:
    store = backend.connected_store()
    issued = backend.directory.issue_onboarding_code(store_id=store.store_id)

    answer = backend.connect(issued.code, pey_webhook_secret=OTHER_WEBHOOK_SECRET)

    assert answer.status == 201
    assert answer.json["store_id"] == store.store_id
    assert answer.json["store_secret"] != store.store_secret.reveal()
    assert (
        backend.vault.get(store.store_id, CredentialKind.PEY_WEBHOOK_SECRET).reveal()
        == OTHER_WEBHOOK_SECRET
    )
    again = ConnectedStore(
        store.store_id, Secret(answer.json["store_secret"]), Secret(answer.json["notify_secret"])
    )
    path = f"/v1/stores/{store.store_id}"
    assert backend.request("GET", path, signed_by=store).status == 403
    assert backend.request("GET", path, signed_by=again).status == 200


@pytest.mark.parametrize(
    "overrides",
    [
        {"onboarding_code": None},
        {"pey_api_key": None},
        {"pey_webhook_secret": None},
        {"site_url": None},
        {"extra": "field"},
        {"onboarding_code": 12345},
        {"onboarding_code": ""},
        {"onboarding_code": "x" * 201},
        {"pey_api_key": ""},
        {"pey_api_key": ["a", "list"]},
        {"pey_api_key": "has spaces in it"},
        {"pey_api_key": "has\nnewline"},
        {"pey_api_key": "k" * 513},
        {"pey_api_key": "clave-ñ"},
        {"pey_webhook_secret": "not-a-webhook-secret"},
        {"pey_webhook_secret": "whsec_"},
        {"pey_webhook_secret": 5},
        {"site_url": "http://tienda.example"},
        {"site_url": "ftp://tienda.example"},
        {"site_url": "https://"},
        {"site_url": "https://user:password@tienda.example"},
        {"site_url": "https://tienda.example/?a=1"},
        {"site_url": "https://tienda.example/#top"},
        {"site_url": "https://tienda.example:port"},
        {"site_url": "https://tienda .example"},
        {"site_url": "tienda.example"},
        {"site_url": "https://" + "a" * 2050 + ".example"},
        {"site_url": 7},
    ],
)
def test_a_malformed_connect_request_is_refused_before_the_code_is_looked_at(
    backend: Backend, overrides: dict[str, Any]
) -> None:
    issued = backend.directory.issue_onboarding_code()

    answer = backend.connect(issued.code, **overrides)

    assert (answer.status, answer.error_code) == (400, "invalid_request")
    assert backend.items(f"STORE#{issued.store_id}") == []
    assert default_fake_api().calls == []
    # No value from the request is echoed back, only field names.
    for value in overrides.values():
        if isinstance(value, str) and len(value) > 8:
            assert value not in answer.body.decode()


@pytest.mark.parametrize(
    "body",
    [b"", b"not json", b"[]", b'"a string"', b"null", b'{"onboarding_code": '],
)
def test_a_body_that_is_not_a_json_object_is_refused(backend: Backend, body: bytes) -> None:
    answer = backend.request("POST", "/v1/stores/connect", body=body)

    assert (answer.status, answer.error_code) == (400, "invalid_request")


def test_an_oversized_body_is_refused(backend: Backend) -> None:
    answer = backend.request("POST", "/v1/stores/connect", body=b'{"x":"' + b"a" * 9000 + b'"}')

    assert (answer.status, answer.error_code) == (413, "body_too_large")


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        ("https://tienda.example/", "https://tienda.example"),
        ("https://Tienda.Example", "https://tienda.example"),
        ("https://tienda.example:8443/tienda/", "https://tienda.example:8443/tienda"),
    ],
)
def test_the_store_url_is_normalized(backend: Backend, given: str, stored: str) -> None:
    issued = backend.directory.issue_onboarding_code()

    assert backend.connect(issued.code, site_url=given).status == 201

    store = backend.directory.get_store(issued.store_id)
    assert store is not None
    assert store.site_url == stored


def test_a_local_stack_may_connect_a_store_on_plain_http(
    backend: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALLOW_HTTP_STORE_URLS", "1")
    issued = backend.directory.issue_onboarding_code()

    answer = backend.connect(issued.code, site_url="http://localhost:8080")

    assert answer.status == 201
    # The adapter is plain http, and says so; API Gateway never is.
    assert answer.json["pey_webhook_url"] == f"http://{HOST}/v1/pey/webhooks/{issued.store_id}"


def test_plain_http_cannot_be_allowed_in_aws(
    backend: Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALLOW_HTTP_STORE_URLS", "1")
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "stores")
    monkeypatch.setenv("PEY_MODE", "live")
    issued = backend.directory.issue_onboarding_code()

    answer = backend.connect(issued.code, site_url="http://tienda.example")

    # The function fails outright: a misconfigured deployment must not look healthy.
    assert answer.status == 500
    assert backend.items(f"STORE#{issued.store_id}") == []


# --- The store's own record -----------------------------------------------------------


def test_a_store_reads_its_own_record(backend: Backend) -> None:
    store = backend.connected_store()

    answer = backend.request("GET", f"/v1/stores/{store.store_id}", signed_by=store)

    assert answer.status == 200
    assert set(answer.json) == {"store_id", "status", "site_url", "connected_at"}
    assert (answer.json["store_id"], answer.json["status"]) == (store.store_id, "active")
    assert answer.json["site_url"] == SITE_URL


def test_a_store_cannot_act_on_another_store(backend: Backend) -> None:
    store, other = backend.connected_store(), backend.connected_store()

    for method, suffix in (("GET", ""), ("POST", "/rotate-secret"), ("PUT", "/pey-webhook-secret")):
        answer = backend.request(
            method,
            f"/v1/stores/{other.store_id}{suffix}",
            body={"pey_webhook_secret": OTHER_WEBHOOK_SECRET} if method == "PUT" else None,
            signed_by=store,
        )
        assert (answer.status, answer.error_code) == (403, "forbidden")

    assert backend.vault.get(other.store_id, CredentialKind.STORE_SECRET) == other.store_secret
    assert (
        backend.vault.get(other.store_id, CredentialKind.PEY_WEBHOOK_SECRET).reveal()
        == PEY_WEBHOOK_SECRET
    )


def test_unsigned_requests_never_reach_the_function(backend: Backend) -> None:
    store = backend.connected_store()
    path = f"/v1/stores/{store.store_id}"

    assert backend.request("GET", path).status == 401
    headers = sign_request(store.store_secret, store_id=store.store_id, method="GET", path=path)
    del headers["webhook-signature"]
    assert backend.request("GET", path, headers=headers).status == 401
    headers["webhook-signature"] = "v1,AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
    assert backend.request("GET", path, headers=headers).status == 403


def test_a_body_swapped_after_signing_is_refused_before_it_is_parsed(backend: Backend) -> None:
    """The authorizer never sees the body, so it lets this through; the function must not."""
    store = backend.connected_store()
    path = f"/v1/stores/{store.store_id}/pey-webhook-secret"
    signed_body = json.dumps({"pey_webhook_secret": PEY_WEBHOOK_SECRET}).encode()
    headers = sign_request(
        store.store_secret, store_id=store.store_id, method="PUT", path=path, body=signed_body
    )

    answer = backend.request(
        "PUT", path, body={"pey_webhook_secret": OTHER_WEBHOOK_SECRET}, headers=headers
    )

    assert (answer.status, answer.error_code) == (401, "body_not_signed")
    assert (
        backend.vault.get(store.store_id, CredentialKind.PEY_WEBHOOK_SECRET).reveal()
        == PEY_WEBHOOK_SECRET
    )


def test_a_request_cannot_be_replayed(backend: Backend) -> None:
    store = backend.connected_store()
    path = f"/v1/stores/{store.store_id}/rotate-secret"
    headers = sign_request(store.store_secret, store_id=store.store_id, method="POST", path=path)

    assert backend.request("POST", path, headers=headers).status == 200
    assert backend.request("POST", path, headers=headers).status == 403


# --- Rotating the store's secrets -------------------------------------------------------


def test_rotation_returns_new_secrets_and_retires_the_old_ones(backend: Backend) -> None:
    store = backend.connected_store()
    path = f"/v1/stores/{store.store_id}"

    answer = backend.request("POST", f"{path}/rotate-secret", signed_by=store)

    assert answer.status == 200
    assert answer.headers["cache-control"] == "no-store"
    assert set(answer.json) == {"store_secret", "notify_secret"}
    rotated = ConnectedStore(
        store.store_id, Secret(answer.json["store_secret"]), Secret(answer.json["notify_secret"])
    )
    assert rotated.store_secret != store.store_secret
    assert rotated.notify_secret != store.notify_secret
    assert backend.vault.get(store.store_id, CredentialKind.STORE_SECRET) == rotated.store_secret
    assert backend.vault.get(store.store_id, CredentialKind.NOTIFY_SECRET) == rotated.notify_secret
    assert backend.request("GET", path, signed_by=store).status == 403
    assert backend.request("GET", path, signed_by=rotated).status == 200
    # The Pey credentials are untouched.
    assert backend.vault.get(store.store_id, CredentialKind.PEY_API_KEY).reveal() == PEY_API_KEY


def test_rotation_takes_no_fields(backend: Backend) -> None:
    store = backend.connected_store()
    path = f"/v1/stores/{store.store_id}/rotate-secret"

    assert backend.request("POST", path, body={}, signed_by=store).status == 200
    rotated = backend.request("POST", path, body={"store_secret": "mine"}, signed_by=store)
    # The first call already rotated the secret, so the second is not this store's any more.
    assert rotated.status == 403


# --- Replacing the Pey webhook secret ---------------------------------------------------


def test_the_pey_webhook_secret_is_replaced_without_calling_pey(backend: Backend) -> None:
    store = backend.connected_store()
    default_fake_api().reset()

    answer = backend.request(
        "PUT",
        f"/v1/stores/{store.store_id}/pey-webhook-secret",
        body={"pey_webhook_secret": OTHER_WEBHOOK_SECRET},
        signed_by=store,
    )

    assert (answer.status, answer.body) == (204, b"")
    assert (
        backend.vault.get(store.store_id, CredentialKind.PEY_WEBHOOK_SECRET).reveal()
        == OTHER_WEBHOOK_SECRET
    )
    assert backend.vault.get(store.store_id, CredentialKind.PEY_API_KEY).reveal() == PEY_API_KEY
    assert default_fake_api().calls == []


@pytest.mark.parametrize(
    "body",
    [
        {"pey_api_key": "a-new-key"},
        {"pey_api_key": "a-new-key", "pey_webhook_secret": OTHER_WEBHOOK_SECRET},
    ],
)
def test_a_signed_request_cannot_change_the_pey_api_key(
    backend: Backend, body: dict[str, Any]
) -> None:
    """``store_secret`` lives in WordPress: it must not decide whose account gets paid."""
    store = backend.connected_store()
    default_fake_api().reset()

    answer = backend.request(
        "PUT", f"/v1/stores/{store.store_id}/pey-webhook-secret", body=body, signed_by=store
    )

    assert (answer.status, answer.error_code) == (400, "invalid_request")
    assert backend.vault.get(store.store_id, CredentialKind.PEY_API_KEY).reveal() == PEY_API_KEY
    # Nothing else changed either, and the key that was sent went nowhere.
    assert (
        backend.vault.get(store.store_id, CredentialKind.PEY_WEBHOOK_SECRET).reveal()
        == PEY_WEBHOOK_SECRET
    )
    assert default_fake_api().calls == []


@pytest.mark.parametrize("method", ["PUT", "POST", "PATCH"])
def test_the_route_that_took_a_pey_api_key_is_gone(backend: Backend, method: str) -> None:
    store = backend.connected_store()

    answer = backend.request(
        method,
        f"/v1/stores/{store.store_id}/pey-credentials",
        body={"pey_api_key": "a-new-key"},
        signed_by=store,
    )

    assert answer.status == 404
    assert backend.vault.get(store.store_id, CredentialKind.PEY_API_KEY).reveal() == PEY_API_KEY


def test_the_pey_api_key_changes_with_a_code_the_operator_issued_for_the_store(
    backend: Backend,
) -> None:
    store = backend.connected_store()
    code = backend.directory.issue_onboarding_code(store_id=store.store_id).code

    answer = backend.connect(code, pey_api_key="a-new-key")

    assert answer.status == 201
    assert answer.json["store_id"] == store.store_id
    assert backend.vault.get(store.store_id, CredentialKind.PEY_API_KEY).reveal() == "a-new-key"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"pey_webhook_secret": "nope"},
        {"pey_webhook_secret": ""},
        {"store_secret": PEY_WEBHOOK_SECRET},
        {"pey_webhook_secret": OTHER_WEBHOOK_SECRET, "site_url": "https://elsewhere.example"},
    ],
)
def test_a_malformed_replacement_is_refused(backend: Backend, body: dict[str, Any]) -> None:
    store = backend.connected_store()

    answer = backend.request(
        "PUT", f"/v1/stores/{store.store_id}/pey-webhook-secret", body=body, signed_by=store
    )

    assert (answer.status, answer.error_code) == (400, "invalid_request")
    assert (
        backend.vault.get(store.store_id, CredentialKind.PEY_WEBHOOK_SECRET).reveal()
        == PEY_WEBHOOK_SECRET
    )


def test_a_suspended_store_is_stopped_by_the_authorizer(backend: Backend) -> None:
    store = backend.connected_store()
    backend.dynamodb.update_item(
        TableName=TABLE_NAME,
        Key={"pk": {"S": f"STORE#{store.store_id}"}, "sk": {"S": "STORE"}},
        UpdateExpression="SET #status = :suspended",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":suspended": {"S": "suspended"}},
    )

    assert backend.request("GET", f"/v1/stores/{store.store_id}", signed_by=store).status == 403


# --- Nothing secret is logged or leaked --------------------------------------------------


def test_no_secret_of_a_store_reaches_the_logs(
    backend: Backend, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    issued = backend.directory.issue_onboarding_code()

    connected = backend.connect(issued.code)
    store = ConnectedStore(
        issued.store_id,
        Secret(connected.json["store_secret"]),
        Secret(connected.json["notify_secret"]),
    )
    backend.connect(issued.code)
    backend.connect(backend.directory.issue_onboarding_code().code, pey_api_key="invalid-KEY-000")
    backend.request(
        "PUT",
        f"/v1/stores/{store.store_id}/pey-webhook-secret",
        body={"pey_api_key": "another-KEY-111", "pey_webhook_secret": OTHER_WEBHOOK_SECRET},
        signed_by=store,
    )
    backend.request(
        "PUT",
        f"/v1/stores/{store.store_id}/pey-webhook-secret",
        body={"pey_webhook_secret": OTHER_WEBHOOK_SECRET},
        signed_by=store,
    )
    rotated = backend.request("POST", f"/v1/stores/{store.store_id}/rotate-secret", signed_by=store)

    assert (connected.status, rotated.status) == (201, 200)
    logged = everything_logged(caplog)
    assert "store connected" in logged
    assert STORE_ID.search(logged)
    secrets = [
        issued.code.reveal(),
        issued.code.reveal().split(".")[1],
        PEY_API_KEY,
        PEY_WEBHOOK_SECRET,
        OTHER_WEBHOOK_SECRET,
        "invalid-KEY-000",
        "another-KEY-111",
        connected.json["store_secret"],
        connected.json["notify_secret"],
        rotated.json["store_secret"],
        rotated.json["notify_secret"],
    ]
    for secret in secrets:
        for form in every_form_of(secret):
            assert form not in logged


def test_a_crash_while_connecting_shows_no_secret(
    backend: Backend, caplog: pytest.LogCaptureFixture
) -> None:
    """KMS refuses in the middle of connect: the function fails, and says only what failed."""

    def refuse(**_: Any) -> None:
        response: Any = {"Error": {"Code": "AccessDeniedException", "Message": "no"}}
        raise ClientError(response, "Encrypt")

    backend.vault._kms.meta.events.register("before-call.kms.Encrypt", refuse)
    caplog.set_level(logging.DEBUG)
    issued = backend.directory.issue_onboarding_code()

    answer = backend.connect(issued.code)

    assert answer.status == 500
    assert json.loads(answer.body) == {"message": "Internal Server Error"}
    logged = everything_logged(caplog)
    assert "UnhandledError" in logged
    assert "kms:Encrypt: AccessDeniedException" in logged
    for secret in (issued.code.reveal(), PEY_API_KEY, PEY_WEBHOOK_SECRET):
        for form in every_form_of(secret):
            assert form not in logged
    # Nothing was written, and the code is still good.
    assert backend.items(f"STORE#{issued.store_id}") == []
    assert backend.directory.check_onboarding_code(issued.code).store_id == issued.store_id
