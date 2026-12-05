"""The signature of a store request: what it covers and what it refuses."""

import base64
import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any

import pytest
from standardwebhooks import Webhook, WebhookVerificationError

from cobro_inmediato.secret import Secret
from cobro_inmediato.store_auth import (
    HEADER_CONTENT_HASH,
    HEADER_ID,
    HEADER_SIGNATURE,
    HEADER_STORE,
    HEADER_TIMESTAMP,
    MESSAGE_ID,
    STORE_ID,
    BodyMismatchError,
    content_hash,
    is_signing_secret,
    new_secret,
    new_store_id,
    raw_body,
    sign_request,
    signed_body,
    signed_payload,
    timestamp_in_tolerance,
    verify_request,
)

VECTOR = json.loads(
    (Path(__file__).parent / "vectors" / "store-request.json").read_text(encoding="utf-8")
)
STORE = "st_0123456789abcdef01234567"
BODY = b'{"amount":"150.00"}'


@pytest.fixture
def secret() -> Secret:
    return new_secret()


def signed(secret: Secret, **overrides: Any) -> dict[str, str]:
    arguments: dict[str, Any] = {
        "store_id": STORE,
        "method": "POST",
        "path": "/v1/charges",
        "body": BODY,
        **overrides,
    }
    return sign_request(secret, **arguments)


def verify(secret: Secret, headers: dict[str, str], **overrides: str) -> None:
    request = {"method": "POST", "path": "/v1/charges", "query": "", **overrides}
    verify_request(secret, headers=headers, **request)


# --- The scheme ----------------------------------------------------------------


def test_the_published_vector_is_what_plain_hmac_gives() -> None:
    """The vector is shared with the plugin's tests: it must not depend on any library."""
    headers = VECTOR["headers"]
    key = base64.b64decode(VECTOR["store_secret"].removeprefix("whsec_"))
    body_hash = hashlib.sha256(VECTOR["body"].encode()).hexdigest()
    payload = f"{VECTOR['method']} {VECTOR['path']}\n{body_hash}"
    signed_content = f"{headers['webhook-id']}.{headers['webhook-timestamp']}.{payload}"
    signature = base64.b64encode(hmac.new(key, signed_content.encode(), hashlib.sha256).digest())

    assert payload == VECTOR["signed_payload"]
    assert headers["cobro-content-sha256"] == body_hash
    assert headers["webhook-signature"] == f"v1,{signature.decode()}"


def test_sign_request_reproduces_the_published_vector() -> None:
    headers = sign_request(
        Secret(VECTOR["store_secret"]),
        store_id=VECTOR["store_id"],
        method=VECTOR["method"],
        path=VECTOR["path"],
        body=VECTOR["body"].encode(),
        message_id=VECTOR["headers"]["webhook-id"],
        timestamp=int(VECTOR["headers"]["webhook-timestamp"]),
    )

    assert headers == VECTOR["headers"]


def test_a_signed_request_verifies(secret: Secret) -> None:
    headers = signed(secret)

    verify(secret, headers)

    assert set(headers) == {
        HEADER_STORE,
        HEADER_CONTENT_HASH,
        HEADER_ID,
        HEADER_TIMESTAMP,
        HEADER_SIGNATURE,
    }
    assert headers[HEADER_CONTENT_HASH] == content_hash(BODY)
    assert MESSAGE_ID.fullmatch(headers[HEADER_ID])


def test_the_signature_is_a_standard_webhooks_signature(secret: Secret) -> None:
    """Any Standard Webhooks library verifies it, given the line that was signed."""
    headers = signed(secret)
    payload = signed_payload("POST", "/v1/charges", "", content_hash(BODY))

    Webhook(secret.reveal()).verify(payload, headers, json_parse=False)


def test_the_query_string_is_part_of_what_is_signed(secret: Secret) -> None:
    headers = signed(secret, method="GET", path="/v1/charges/abc", query="refresh=1", body=b"")

    verify(secret, headers, method="GET", path="/v1/charges/abc", query="refresh=1")
    assert signed_payload("get", "/v1/x", "a=1", "00") == b"GET /v1/x?a=1\n00"
    assert signed_payload("GET", "/v1/x", "", "00") == b"GET /v1/x\n00"


@pytest.mark.parametrize(
    "request_as_received",
    [
        {"method": "PUT"},
        {"path": "/v1/charges/other"},
        {"path": "/v1/stores/st_0123456789abcdef01234567/rotate-secret"},
        {"query": "refresh=1"},
    ],
)
def test_a_signature_does_not_carry_over_to_another_request(
    secret: Secret, request_as_received: dict[str, str]
) -> None:
    headers = signed(secret)

    with pytest.raises(WebhookVerificationError):
        verify(secret, headers, **request_as_received)


@pytest.mark.parametrize(
    ("header", "value"),
    [
        (HEADER_CONTENT_HASH, content_hash(b'{"amount":"1500.00"}')),
        (HEADER_ID, "msg_00000000000000000000000000000000"),
        (HEADER_SIGNATURE, "v1,AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="),
        (HEADER_SIGNATURE, "v2,not-a-version-we-know"),
        (HEADER_SIGNATURE, "garbage"),
    ],
)
def test_a_changed_header_breaks_the_signature(secret: Secret, header: str, value: str) -> None:
    headers = {**signed(secret), header: value}

    with pytest.raises(WebhookVerificationError):
        verify(secret, headers)


def test_another_stores_secret_does_not_verify(secret: Secret) -> None:
    with pytest.raises(WebhookVerificationError):
        verify(new_secret(), signed(secret))


@pytest.mark.parametrize("age", [-301, 301, 86_400])
def test_a_timestamp_outside_five_minutes_is_refused(secret: Secret, age: int) -> None:
    headers = signed(secret, timestamp=int(time.time()) - age)

    with pytest.raises(WebhookVerificationError):
        verify(secret, headers)


def test_one_of_several_signatures_is_enough(secret: Secret) -> None:
    """Standard Webhooks lets a sender sign with an old and a new secret during a rotation."""
    headers = signed(secret)
    headers[HEADER_SIGNATURE] = f"v1,AAAA {headers[HEADER_SIGNATURE]}"

    verify(secret, headers)


@pytest.mark.parametrize(
    ("header", "now", "accepted"),
    [
        ("1000", 1000.0, True),
        ("1000", 1300.0, True),
        ("1000", 700.0, True),
        ("1000", 1301.0, False),
        ("1000", 699.0, False),
        ("", 1000.0, False),
        ("-1000", 1000.0, False),
        ("1000.5", 1000.0, False),
        ("1e3", 1000.0, False),
        (" 1000", 1000.0, False),
        ("9" * 13, 1000.0, False),
    ],
)
def test_the_cheap_timestamp_check(header: str, now: float, accepted: bool) -> None:
    assert timestamp_in_tolerance(header, now=now) is accepted


# --- Secrets and ids -------------------------------------------------------------


def test_new_secrets_are_standard_and_never_repeat() -> None:
    first, second = new_secret(), new_secret()

    assert first != second
    assert is_signing_secret(first.reveal())
    assert len(base64.b64decode(first.reveal().removeprefix("whsec_"))) == 32


def test_new_store_ids_match_the_pattern_and_never_repeat() -> None:
    first, second = new_store_id(), new_store_id()

    assert first != second
    assert STORE_ID.fullmatch(first)


@pytest.mark.parametrize(
    "value",
    [
        "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw",
        "whsec_" + base64.b64encode(bytes(64)).decode(),
    ],
)
def test_a_standard_secret_is_recognized(value: str) -> None:
    assert is_signing_secret(value)


@pytest.mark.parametrize(
    "value",
    [
        None,
        123,
        "",
        "whsec_",
        "MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw",
        "whsec_short",
        "whsec_not base64 at all, no no no!",
        "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaS",
        "whsec_" + "A" * 132,
        "WHSEC_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw",
    ],
)
def test_anything_else_is_not_a_signing_secret(value: object) -> None:
    assert not is_signing_secret(value)


# --- The body, in the function behind the authorizer -----------------------------


def event_with(body: bytes, *, vouched_hash: str, base64_encoded: bool = False) -> dict[str, Any]:
    return {
        "body": base64.b64encode(body).decode() if base64_encoded else body.decode(),
        "isBase64Encoded": base64_encoded,
        "requestContext": {
            "authorizer": {"lambda": {"store_id": STORE, "body_sha256": vouched_hash}}
        },
    }


@pytest.mark.parametrize("base64_encoded", [False, True])
def test_the_signed_body_is_handed_over_with_its_store(base64_encoded: bool) -> None:
    event = event_with(BODY, vouched_hash=content_hash(BODY), base64_encoded=base64_encoded)

    assert signed_body(event) == (STORE, BODY)


def test_a_request_without_a_body_is_the_empty_body() -> None:
    event = {
        "requestContext": {
            "authorizer": {"lambda": {"store_id": STORE, "body_sha256": content_hash(b"")}}
        }
    }

    assert raw_body(event) == b""
    assert signed_body(event) == (STORE, b"")


def test_a_body_that_was_not_the_signed_one_is_refused() -> None:
    event = event_with(b'{"amount":"1500.00"}', vouched_hash=content_hash(BODY))

    with pytest.raises(BodyMismatchError):
        signed_body(event)


def test_a_route_that_skipped_the_authorizer_fails_loudly() -> None:
    with pytest.raises(KeyError):
        signed_body({"body": BODY.decode(), "requestContext": {}})
