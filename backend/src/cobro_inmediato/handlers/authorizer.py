"""Lambda authorizer of the store routes: decides whether a request comes from the store it names.

API Gateway calls it before any route marked ``"auth": "store"`` and only lets the request
through when it answers ``isAuthorized``. It checks, in this order and stopping at the
first failure:

1. the five headers are present and well formed (``store_auth.py`` describes them);
2. the timestamp is within five minutes of now;
3. the store exists and is active;
4. the signature verifies with that store's ``store_secret``;
5. the ``webhook-id`` was not used before.

The nonce is recorded last, so only a request with a valid signature can write to the table.
The function behind the route still has one check to make, which needs the body:
``store_auth.signed_body``.

A refusal is logged with its reason and never explained to the caller, who gets API
Gateway's own 403. A failure of DynamoDB or KMS is raised, so that the caller gets a 500
and not a refusal that looks like its own fault.
"""

import time
from typing import Any

from aws_lambda_powertools import Logger
from aws_lambda_powertools.utilities.typing import LambdaContext
from standardwebhooks import WebhookVerificationError

from cobro_inmediato.api import guarded
from cobro_inmediato.credentials import (
    CredentialError,
    CredentialKind,
    CredentialNotFoundError,
    CredentialUnreadableError,
    credential_vault,
)
from cobro_inmediato.store_auth import (
    CONTENT_HASH,
    HEADER_CONTENT_HASH,
    HEADER_ID,
    HEADER_SIGNATURE,
    HEADER_STORE,
    HEADER_TIMESTAMP,
    MESSAGE_ID,
    STORE_ID,
    timestamp_in_tolerance,
    verify_request,
)
from cobro_inmediato.stores import store_directory

logger = Logger()

_MAX_SIGNATURE_HEADER = 512
_UNREADABLE = "store secret is unreadable"
DENIED: dict[str, Any] = {"isAuthorized": False}


def _header_problem(headers: dict[str, str]) -> str | None:
    """What is wrong with the request's headers, if anything. Needs no data and no secret."""
    if not MESSAGE_ID.fullmatch(headers.get(HEADER_ID, "")):
        return "malformed request id"
    if not CONTENT_HASH.fullmatch(headers.get(HEADER_CONTENT_HASH, "")):
        return "malformed content hash"
    if not 0 < len(headers.get(HEADER_SIGNATURE, "")) <= _MAX_SIGNATURE_HEADER:
        return "malformed signature"
    if not timestamp_in_tolerance(headers.get(HEADER_TIMESTAMP, ""), now=time.time()):
        return "timestamp outside tolerance"
    return None


def _signature_problem(event: dict[str, Any], headers: dict[str, str], store_id: str) -> str | None:
    """Why the signature is not this store's, if it is not."""
    try:
        verify_request(
            credential_vault().get(store_id, CredentialKind.STORE_SECRET),
            headers=headers,
            method=str(event["requestContext"]["http"]["method"]),
            path=str(event["rawPath"]),
            query=str(event.get("rawQueryString") or ""),
        )
    except WebhookVerificationError:
        return "signature does not verify"
    except CredentialNotFoundError:
        return "store has no secret"
    except CredentialUnreadableError:
        return _UNREADABLE
    return None


def _refusal(event: dict[str, Any], headers: dict[str, str], store_id: str) -> str | None:
    """Why this request is refused, or ``None`` when it is the store's and it is new."""
    problem = _header_problem(headers)
    if problem is not None:
        return problem
    directory = store_directory()
    store = directory.get_store(store_id)
    if store is None or not store.is_active:
        return "unknown or inactive store"
    problem = _signature_problem(event, headers, store_id)
    if problem is not None:
        return problem
    if not directory.use_nonce(store_id, headers[HEADER_ID]):
        return "request id already used"
    return None


def _authorize(event: dict[str, Any]) -> dict[str, Any]:
    headers: dict[str, str] = {
        str(name).lower(): str(value) for name, value in (event.get("headers") or {}).items()
    }
    store_id = headers.get(HEADER_STORE, "")
    # Nothing from the request is logged before it has been checked against a pattern.
    if not STORE_ID.fullmatch(store_id):
        logger.warning("store request denied", reason="malformed store id")
        return DENIED

    reason = _refusal(event, headers, store_id)
    if reason == _UNREADABLE:
        # Not the caller's doing: the stored secret does not decrypt. Worth an operator's eye.
        logger.error("store request denied", reason=reason, store_id=store_id)
        return DENIED
    if reason is not None:
        logger.warning("store request denied", reason=reason, store_id=store_id)
        return DENIED
    return {
        "isAuthorized": True,
        "context": {"store_id": store_id, "body_sha256": headers[HEADER_CONTENT_HASH]},
    }


@logger.inject_lambda_context
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    return guarded(lambda: _authorize(event), safe=(CredentialError,))
