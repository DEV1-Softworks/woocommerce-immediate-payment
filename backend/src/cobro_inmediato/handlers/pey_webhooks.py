"""Receives Pey's webhooks: ``POST /v1/pey/webhooks/{store_id}`` (public, signed by Pey).

Each store gives Pey its own URL, so the path says whose secret signs the request. In this
order, stopping at the first failure:

1. the store id and the Standard Webhooks headers are well formed, and the timestamp is
   within five minutes of now (no data and no secret needed);
2. the store exists and is active;
3. the signature over the raw body verifies with that store's Pey webhook secret;
4. only then is the body parsed, and only to learn what to ask Pey about;
5. the delivery is recorded by its ``webhook-id`` and its work is queued for the confirmer.

Nothing here believes the payload. What is queued is "ask Pey about this transaction" or
"ask Pey about this payment link", and the confirmer does the asking with the store's API
key. The answer to Pey is 200 as soon as the work is on the queue, and also for an event
there is nothing to do about, so that Pey does not keep sending it.

The payload carries the payer's CLABE: it is never logged and never stored.
"""

import json
import time
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any

from aws_lambda_powertools import Logger
from aws_lambda_powertools.event_handler import APIGatewayHttpResolver, Response
from aws_lambda_powertools.logging import correlation_paths
from aws_lambda_powertools.utilities.typing import LambdaContext
from standardwebhooks import Webhook, WebhookVerificationError

from cobro_inmediato import queues
from cobro_inmediato.api import ApiError, error_response, guarded, json_response
from cobro_inmediato.credentials import (
    CredentialError,
    CredentialKind,
    CredentialNotFoundError,
    credential_vault,
)
from cobro_inmediato.deliveries import deliveries
from cobro_inmediato.store_auth import (
    HEADER_ID,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    STORE_ID,
    raw_body,
    timestamp_in_tolerance,
)
from cobro_inmediato.stores import StoreError, store_directory

logger = Logger()
app = APIGatewayHttpResolver()

# Pey's largest event lists the payments of a link. Far below this.
MAX_BODY_BYTES = 256 * 1024
_MAX_ID_HEADER = 256
_MAX_SIGNATURE_HEADER = 1024

EVENT_QR_PAID = "codi.qr.payment_received"
EVENT_PUSH_PAID = "codi.pn.payment_received"
EVENT_LINK_UPDATED = "payment_link.status_updated"
# Known, and nothing to do: the merchant's bank account changed.
EVENT_BANK_ACCOUNT = "bank.account.updated"
EVENT_OTHER = "other"


@app.post("/v1/pey/webhooks/<store_id>")
def receive(store_id: str) -> Response[str]:
    event = app.current_event.raw_event
    headers: dict[str, str] = {
        str(name).lower(): str(value) for name, value in (event.get("headers") or {}).items()
    }
    # Nothing from the request is logged before it has been checked against a pattern.
    if not STORE_ID.fullmatch(store_id):
        raise _unknown_store()
    body = raw_body(event)
    if len(body) > MAX_BODY_BYTES:
        raise ApiError(
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body_too_large", "The body is too large."
        )
    problem = _header_problem(headers)
    if problem is not None:
        raise _refused(store_id, problem)

    store = store_directory().get_store(store_id)
    if store is None or not store.is_active:
        logger.warning("pey webhook refused", reason="unknown store", store_id=store_id)
        raise _unknown_store()
    problem = _signature_problem(store_id, body, headers)
    if problem is not None:
        raise _refused(store_id, problem)

    # Verified. From here on the answer is 200 unless the work could not be kept.
    event_type, work = _work(store_id, body)
    if work is None:
        logger.info("pey webhook acknowledged", store_id=store_id, event_type=event_type)
        return _received()

    record, webhook_id, now = deliveries(), headers[HEADER_ID], _now()
    first = record.record(store_id, webhook_id, event_type=event_type, now=now)
    if not first and record.was_queued(store_id, webhook_id):
        logger.info("pey webhook repeated", store_id=store_id, event_type=event_type)
        return _received()
    # If this fails the function fails, Pey gets a 500 and sends the event again.
    queues.send(queues.CONFIRMATIONS, work)
    record.mark_queued(store_id, webhook_id, now=now)
    logger.info("pey webhook accepted", store_id=store_id, event_type=event_type, first=first)
    return _received()


# --- Helpers -----------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(UTC)


def _received() -> Response[str]:
    return json_response(HTTPStatus.OK, {"received": True})


def _unknown_store() -> ApiError:
    return ApiError(HTTPStatus.NOT_FOUND, "store_not_found", "No store has this webhook address.")


def _refused(store_id: str, reason: str) -> ApiError:
    logger.warning("pey webhook refused", reason=reason, store_id=store_id)
    return ApiError(
        HTTPStatus.UNAUTHORIZED, "invalid_signature", "The request is not signed by Pey."
    )


def _header_problem(headers: dict[str, str]) -> str | None:
    """What is wrong with the request's headers, if anything. Needs no data and no secret."""
    # TODO(pey-docs): Pey's docs name `webhook-id` and `webhook-signature` only. Standard
    # Webhooks, which Pey says it follows, also sends `webhook-timestamp`, and signs it
    # (known gap 14).
    webhook_id = headers.get(HEADER_ID, "")
    if not 0 < len(webhook_id) <= _MAX_ID_HEADER or not webhook_id.isprintable():
        return "malformed webhook id"
    if not 0 < len(headers.get(HEADER_SIGNATURE, "")) <= _MAX_SIGNATURE_HEADER:
        return "malformed signature"
    if not timestamp_in_tolerance(headers.get(HEADER_TIMESTAMP, ""), now=time.time()):
        return "timestamp outside tolerance"
    return None


def _signature_problem(store_id: str, body: bytes, headers: dict[str, str]) -> str | None:
    """Why the signature is not Pey's for this store, if it is not."""
    try:
        Webhook(
            credential_vault().get(store_id, CredentialKind.PEY_WEBHOOK_SECRET).reveal()
        ).verify(body, headers, json_parse=False)
    except WebhookVerificationError:
        return "signature does not verify"
    except CredentialNotFoundError:
        return "store has no pey webhook secret"
    return None


def _work(store_id: str, body: bytes) -> tuple[str, dict[str, Any] | None]:
    """The kind of event, and what the confirmer has to ask Pey because of it, if anything.

    Pey's events are flat JSON objects with a ``type``. Whatever else the body says is a
    hint and nothing more: only the id of the thing to ask about is taken from it.
    """
    decoded: Any = None
    try:
        decoded = json.loads(body)
    except ValueError:
        decoded = None
    if not isinstance(decoded, dict):
        return EVENT_OTHER, None
    event_type = decoded.get("type")
    if event_type in (EVENT_QR_PAID, EVENT_PUSH_PAID):
        return event_type, _ask(store_id, queues.KIND_TRANSACTION, decoded.get("transactionId"))
    if event_type == EVENT_LINK_UPDATED:
        return event_type, _ask(store_id, queues.KIND_LINK, decoded.get("paymentLinkId"))
    return (EVENT_BANK_ACCOUNT if event_type == EVENT_BANK_ACCOUNT else EVENT_OTHER), None


def _ask(store_id: str, kind: str, pey_id: object) -> dict[str, Any] | None:
    if not isinstance(pey_id, str) or not queues.PEY_ID.fullmatch(pey_id):
        return None
    return {"kind": kind, "store_id": store_id, "id": pey_id}


def _refuse(error: ApiError) -> Response[str]:
    return error_response(error)


app.exception_handler(ApiError)(_refuse)


@logger.inject_lambda_context(correlation_id_path=correlation_paths.API_GATEWAY_HTTP)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    return guarded(lambda: app.resolve(event, context), safe=(CredentialError, StoreError))
