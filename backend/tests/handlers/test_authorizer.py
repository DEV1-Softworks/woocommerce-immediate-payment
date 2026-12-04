"""The Lambda authorizer of the store routes, called the way API Gateway calls it."""

import time
from dataclasses import replace
from typing import Any

import pytest
from botocore.exceptions import ClientError

from cobro_inmediato.api import UnhandledError
from cobro_inmediato.credentials import CredentialKind
from cobro_inmediato.handlers import authorizer
from cobro_inmediato.store_auth import (
    HEADER_CONTENT_HASH,
    HEADER_ID,
    HEADER_SIGNATURE,
    HEADER_STORE,
    HEADER_TIMESTAMP,
    content_hash,
    new_secret,
    sign_request,
)
from local_adapter.server import LocalLambdaContext
from tests.support import TABLE_NAME, Backend, ConnectedStore

BODY = b'{"amount":"150.00"}'
PATH = "/v1/charges"


def event_for(
    headers: dict[str, str], *, method: str = "POST", path: str = PATH, query: str = ""
) -> dict[str, Any]:
    """An authorizer event, payload format 2.0. There is no body in it: there never is."""
    return {
        "version": "2.0",
        "type": "REQUEST",
        "routeKey": f"{method} {path}",
        "rawPath": path,
        "rawQueryString": query,
        "headers": dict(headers),
        "requestContext": {"http": {"method": method, "path": path}},
    }


def signed(store: ConnectedStore, **overrides: Any) -> dict[str, str]:
    arguments: dict[str, Any] = {
        "store_id": store.store_id,
        "method": "POST",
        "path": PATH,
        "body": BODY,
        **overrides,
    }
    return sign_request(store.store_secret, **arguments)


def decide(event: dict[str, Any]) -> dict[str, Any]:
    return authorizer.handler(event, LocalLambdaContext(function_name="authorizer"))  # type: ignore[arg-type]


def denial_reason(caplog: pytest.LogCaptureFixture) -> str:
    [denial] = [r for r in caplog.records if r.getMessage() == "store request denied"]
    return str(denial.__dict__["reason"])


def everything_logged(caplog: pytest.LogCaptureFixture) -> str:
    return caplog.text + "".join(repr(vars(record)) for record in caplog.records)


@pytest.fixture
def store(backend: Backend) -> ConnectedStore:
    return backend.connected_store()


# --- Allowed ------------------------------------------------------------------------


def test_a_request_signed_by_its_store_is_let_through(store: ConnectedStore) -> None:
    decision = decide(event_for(signed(store)))

    assert decision == {
        "isAuthorized": True,
        "context": {"store_id": store.store_id, "body_sha256": content_hash(BODY)},
    }


def test_header_names_are_matched_whatever_their_case(store: ConnectedStore) -> None:
    headers = {name.title(): value for name, value in signed(store).items()}

    assert decide(event_for(headers))["isAuthorized"] is True


def test_the_nonce_of_an_accepted_request_is_recorded(
    backend: Backend, store: ConnectedStore
) -> None:
    headers = signed(store)
    decide(event_for(headers))

    [nonce] = backend.items(f"NONCE#{store.store_id}#{headers[HEADER_ID]}")
    assert int(time.time()) + 590 <= int(nonce["ttl"]["N"]) <= int(time.time()) + 610


# --- Denied -------------------------------------------------------------------------


def test_the_same_request_is_not_accepted_twice(
    store: ConnectedStore, caplog: pytest.LogCaptureFixture
) -> None:
    event = event_for(signed(store))

    assert decide(event)["isAuthorized"] is True
    caplog.clear()
    assert decide(event) == {"isAuthorized": False}
    assert denial_reason(caplog) == "request id already used"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({HEADER_STORE: "st_ffffffffffffffffffffffff"}, "unknown or inactive store"),
        ({HEADER_STORE: "../../etc/passwd"}, "malformed store id"),
        ({HEADER_STORE: ""}, "malformed store id"),
        ({HEADER_ID: "short"}, "malformed request id"),
        ({HEADER_ID: "msg with spaces 0123456789"}, "malformed request id"),
        ({HEADER_CONTENT_HASH: "abc"}, "malformed content hash"),
        ({HEADER_CONTENT_HASH: content_hash(b"another body")}, "signature does not verify"),
        ({HEADER_SIGNATURE: ""}, "malformed signature"),
        ({HEADER_SIGNATURE: "v1," + "A" * 600}, "malformed signature"),
        (
            {HEADER_SIGNATURE: "v1,AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="},
            "signature does not verify",
        ),
        ({HEADER_TIMESTAMP: "yesterday"}, "timestamp outside tolerance"),
        ({HEADER_TIMESTAMP: str(int(time.time()) - 3600)}, "timestamp outside tolerance"),
        ({HEADER_TIMESTAMP: str(int(time.time()) + 3600)}, "timestamp outside tolerance"),
    ],
)
def test_a_request_with_a_bad_header_is_denied(
    backend: Backend,
    store: ConnectedStore,
    caplog: pytest.LogCaptureFixture,
    change: dict[str, str],
    reason: str,
) -> None:
    headers = {**signed(store), **change}
    caplog.clear()

    assert decide(event_for(headers)) == {"isAuthorized": False}
    assert denial_reason(caplog) == reason
    # A refused request leaves no trace in the table.
    assert "NONCE#" not in backend.everything_stored()


@pytest.mark.parametrize(
    "missing", [HEADER_STORE, HEADER_ID, HEADER_CONTENT_HASH, HEADER_SIGNATURE, HEADER_TIMESTAMP]
)
def test_a_request_without_one_of_the_headers_is_denied(
    store: ConnectedStore, missing: str
) -> None:
    headers = signed(store)
    del headers[missing]

    assert decide(event_for(headers)) == {"isAuthorized": False}


@pytest.mark.parametrize(
    "received",
    [
        {"method": "PUT"},
        {"path": "/v1/charges/other"},
        {"query": "admin=1"},
    ],
)
def test_a_signature_for_another_request_is_denied(
    store: ConnectedStore, received: dict[str, str]
) -> None:
    assert decide(event_for(signed(store), **received)) == {"isAuthorized": False}


def test_a_request_signed_with_another_stores_secret_is_denied(
    backend: Backend, store: ConnectedStore
) -> None:
    other = backend.connected_store()
    impostor = replace(other, store_id=store.store_id)

    assert decide(event_for(signed(impostor))) == {"isAuthorized": False}
    # Each store's own signature still works.
    assert decide(event_for(signed(other)))["isAuthorized"] is True


def test_the_notify_secret_does_not_sign_requests(store: ConnectedStore) -> None:
    wrong = replace(store, store_secret=store.notify_secret)

    assert decide(event_for(signed(wrong))) == {"isAuthorized": False}


def test_a_store_that_is_not_active_is_denied(
    backend: Backend, store: ConnectedStore, caplog: pytest.LogCaptureFixture
) -> None:
    backend.dynamodb.update_item(
        TableName=TABLE_NAME,
        Key={"pk": {"S": f"STORE#{store.store_id}"}, "sk": {"S": "STORE"}},
        UpdateExpression="SET #status = :suspended",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":suspended": {"S": "suspended"}},
    )
    caplog.clear()

    assert decide(event_for(signed(store))) == {"isAuthorized": False}
    assert denial_reason(caplog) == "unknown or inactive store"


def test_a_store_whose_secret_is_gone_is_denied(
    backend: Backend, store: ConnectedStore, caplog: pytest.LogCaptureFixture
) -> None:
    backend.vault.delete(store.store_id, CredentialKind.STORE_SECRET)
    caplog.clear()

    assert decide(event_for(signed(store))) == {"isAuthorized": False}
    assert denial_reason(caplog) == "store has no secret"


def test_a_secret_that_does_not_decrypt_is_denied_and_logged_as_an_error(
    backend: Backend, store: ConnectedStore, caplog: pytest.LogCaptureFixture
) -> None:
    """The ciphertext of another store's secret, copied into this store's slot."""
    other = backend.connected_store()
    [foreign] = [
        item
        for item in backend.items(f"STORE#{other.store_id}")
        if item["sk"]["S"] == "CREDENTIAL#store_secret"
    ]
    backend.dynamodb.put_item(
        TableName=TABLE_NAME, Item={**foreign, "pk": {"S": f"STORE#{store.store_id}"}}
    )
    caplog.clear()

    assert decide(event_for(signed(other, store_id=store.store_id))) == {"isAuthorized": False}
    [denial] = [r for r in caplog.records if r.getMessage() == "store request denied"]
    assert (denial.levelname, denial.__dict__["reason"]) == ("ERROR", "store secret is unreadable")


# --- Failures that are not the caller's ---------------------------------------------


def test_an_outage_is_an_error_not_a_refusal(backend: Backend, store: ConnectedStore) -> None:
    def refuse(**_: Any) -> None:
        response: Any = {"Error": {"Code": "KMSInternalException", "Message": "down"}}
        raise ClientError(response, "Decrypt")

    # The vault has its own KMS client: the refusal is planted there.
    backend.vault._kms.meta.events.register("before-call.kms.Decrypt", refuse)

    with pytest.raises(UnhandledError) as error:
        decide(event_for(signed(store)))

    # The operator learns what failed; the vault's errors are safe to print.
    assert "CredentialServiceError" in str(error.value)
    assert "kms:Decrypt: KMSInternalException" in str(error.value)
    assert error.value.__cause__ is None
    assert error.value.__context__ is None


# --- What the logs hold --------------------------------------------------------------


def test_nothing_secret_or_unchecked_reaches_the_logs(
    backend: Backend, store: ConnectedStore, caplog: pytest.LogCaptureFixture
) -> None:
    good = signed(store)
    forged = signed(
        ConnectedStore(store.store_id, new_secret(), new_secret()),
        message_id="msg_forged_0123456789abcdef",
    )
    hostile = {**signed(store), HEADER_STORE: 'st_"}\n{"level":"INFO","message":"forged line'}
    caplog.clear()

    decide(event_for(good))
    decide(event_for(forged))
    decide(event_for(hostile))

    logged = everything_logged(caplog)
    assert logged.count("store request denied") >= 2
    assert store.store_secret.reveal() not in logged
    assert store.store_secret.reveal().removeprefix("whsec_") not in logged
    for headers in (good, forged):
        assert headers[HEADER_SIGNATURE] not in logged
        assert headers[HEADER_SIGNATURE].removeprefix("v1,") not in logged
    # A store id that failed its pattern is never written, so it cannot forge a log line.
    assert "forged line" not in logged
