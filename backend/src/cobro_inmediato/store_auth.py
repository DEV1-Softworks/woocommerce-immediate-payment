"""How a store signs its requests to the backend, and how the backend checks them.

The scheme is Standard Webhooks (https://www.standardwebhooks.com): the headers
``webhook-id``, ``webhook-timestamp`` and ``webhook-signature``, an HMAC-SHA256 keyed with
the store's ``store_secret``, a five-minute tolerance on the timestamp, and the id used
once. Two more headers say who signs and what was signed:

- ``cobro-store-id``: the store, so that the backend knows which secret to check with.
- ``cobro-content-sha256``: the SHA-256 of the request body, in hexadecimal.

What is signed is not the body itself but one line naming the request and that hash::

    POST /v1/charges
    9f86d081884c7d659a2feae0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08

The reason is API Gateway: a Lambda authorizer is never given the request body. Signing the
hash lets the authorizer verify the signature in full, and the function behind it only has
to compare the body it received with the hash that was signed, before parsing it
(``signed_body``). That function needs no secret at all. As a bonus the signature covers
the method and the path, so a signed request cannot be replayed against another route.

``sign_request`` is the reference implementation for the plugin, and what the tests and the
local tools use.
"""

import base64
import hashlib
import hmac
import re
import secrets
import time
from datetime import UTC, datetime
from typing import Any

from standardwebhooks import Webhook

from cobro_inmediato.secret import Secret

HEADER_ID = "webhook-id"
HEADER_TIMESTAMP = "webhook-timestamp"
HEADER_SIGNATURE = "webhook-signature"
HEADER_STORE = "cobro-store-id"
HEADER_CONTENT_HASH = "cobro-content-sha256"

TOLERANCE_SECONDS = 300
SECRET_PREFIX = "whsec_"  # noqa: S105 - the prefix every Standard Webhooks secret has

STORE_ID = re.compile(r"st_[0-9a-f]{24}")
MESSAGE_ID = re.compile(r"[A-Za-z0-9_.-]{16,128}")
CONTENT_HASH = re.compile(r"[0-9a-f]{64}")
_TIMESTAMP = re.compile(r"[0-9]{1,12}")
_BASE64 = re.compile(r"[A-Za-z0-9+/]+={0,2}")
# A key of 16 to 96 bytes, in base64. The specification asks for 24 to 64 bytes.
_MIN_ENCODED_KEY, _MAX_ENCODED_KEY = 24, 128


class BodyMismatchError(Exception):
    """The body that reached the function is not the one the store signed."""


def new_store_id() -> str:
    return f"st_{secrets.token_hex(12)}"


def new_secret() -> Secret:
    """A fresh signing secret in the Standard Webhooks format: ``whsec_`` and 32 bytes."""
    return Secret(SECRET_PREFIX + base64.b64encode(secrets.token_bytes(32)).decode())


def is_signing_secret(value: object) -> bool:
    """Whether a string looks like a Standard Webhooks secret (``whsec_`` plus base64)."""
    if not isinstance(value, str) or not value.startswith(SECRET_PREFIX):
        return False
    encoded = value.removeprefix(SECRET_PREFIX)
    return (
        bool(_BASE64.fullmatch(encoded))
        and len(encoded) % 4 == 0
        and _MIN_ENCODED_KEY <= len(encoded) <= _MAX_ENCODED_KEY
    )


def content_hash(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def signed_payload(method: str, path: str, query: str, body_hash: str) -> bytes:
    """The text a store signs for one request. ``query`` is the raw query string, if any."""
    target = f"{path}?{query}" if query else path
    return f"{method.upper()} {target}\n{body_hash}".encode()


def sign_request(
    secret: Secret,
    *,
    store_id: str,
    method: str,
    path: str,
    query: str = "",
    body: bytes = b"",
    message_id: str | None = None,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Return the five headers that authenticate a request from this store."""
    message_id = message_id or f"msg_{secrets.token_hex(16)}"
    timestamp = int(time.time()) if timestamp is None else timestamp
    body_hash = content_hash(body)
    return {
        HEADER_STORE: store_id,
        HEADER_CONTENT_HASH: body_hash,
        HEADER_ID: message_id,
        HEADER_TIMESTAMP: str(timestamp),
        HEADER_SIGNATURE: Webhook(secret.reveal()).sign(
            message_id,
            datetime.fromtimestamp(timestamp, UTC),
            signed_payload(method, path, query, body_hash),
        ),
    }


def timestamp_in_tolerance(header: str, *, now: float) -> bool:
    """A cheap check to make before fetching any secret. The library checks again."""
    return bool(_TIMESTAMP.fullmatch(header)) and abs(now - int(header)) <= TOLERANCE_SECONDS


def verify_request(
    secret: Secret,
    *,
    headers: dict[str, str],
    method: str,
    path: str,
    query: str,
) -> None:
    """Check the signature of a request. Raises ``WebhookVerificationError`` when it fails.

    ``headers`` must have lower-case names, as API Gateway delivers them.
    """
    Webhook(secret.reveal()).verify(
        signed_payload(method, path, query, headers[HEADER_CONTENT_HASH]),
        headers,
        json_parse=False,
    )


def raw_body(event: dict[str, Any]) -> bytes:
    """The request body as the client sent it. API Gateway base64-encodes binary bodies."""
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        return base64.b64decode(body)
    return str(body).encode()


def signed_body(event: dict[str, Any]) -> tuple[str, bytes]:
    """Return the authenticated store id and the body, once the body is known to be signed.

    Call this before parsing anything. The authorizer has verified the signature over the
    hash; this is the other half of the check, the one that needs the body. A route that
    reaches a function without having gone through the authorizer raises ``KeyError``,
    which is a deployment mistake and must fail loudly.
    """
    vouched = event["requestContext"]["authorizer"]["lambda"]
    store_id, expected = str(vouched["store_id"]), str(vouched["body_sha256"])
    body = raw_body(event)
    if not hmac.compare_digest(content_hash(body), expected):
        raise BodyMismatchError
    return store_id, body
