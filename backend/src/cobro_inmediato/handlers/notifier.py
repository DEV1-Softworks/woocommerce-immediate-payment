"""Tells a store what happened to one of its charges. Consumes the ``notifications`` queue.

A message is ``{"store_id", "id", "body"}``. The function signs the body with the store's
``notify_secret`` (Standard Webhooks, the same scheme as everything else) and POSTs it to the
plugin's receiver::

    POST <site_url>/?rest_route=/cobro-inmediato/v1/notify
    webhook-id: <id>            the same for every delivery of the same notification
    webhook-timestamp: <now>
    webhook-signature: v1,<...>

``rest_route`` reaches the WordPress REST API whatever the site's permalink settings are.
Any 2xx answer ends the matter. Anything else leaves the message on the queue: it is sent
again after 30 seconds, then a minute, two... and after its last try it goes to the
dead-letter queue, where an alarm watches. The plugin does not depend on that: it also asks
for the charge by itself.

The same notification can be delivered more than once (a retry after an answer that got
lost, or the same outcome reached twice). The plugin tells by the ``webhook-id``.

Redirects are not followed, and outside the local stack the store must be on a public
address: the URL was given by whoever connected the store.
"""

import ipaddress
import json
import re
import socket
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
from aws_lambda_powertools import Logger
from aws_lambda_powertools.utilities.typing import LambdaContext
from standardwebhooks import Webhook

from cobro_inmediato import queues
from cobro_inmediato.api import guarded
from cobro_inmediato.credentials import (
    CredentialError,
    CredentialKind,
    CredentialNotFoundError,
    credential_vault,
)
from cobro_inmediato.queues import TryLaterError
from cobro_inmediato.store_auth import HEADER_ID, HEADER_SIGNATURE, HEADER_TIMESTAMP, STORE_ID
from cobro_inmediato.stores import StoreError, local_stores_allowed, store_directory

logger = Logger()

NOTIFY_ROUTE = "/?rest_route=/cobro-inmediato/v1/notify"
USER_AGENT = "CobroInmediato-Notifier/1"
# A WordPress site that takes longer than this to take a small POST is as good as down.
TIMEOUT = httpx.Timeout(8.0, connect=4.0)
TIME_FOR_ONE = timedelta(seconds=15)

_NOTIFICATION_ID = re.compile(r"[A-Za-z0-9_.-]{1,200}")
_OK = range(200, 300)
# Replaced in tests, to answer in the store's place.
_transport: httpx.BaseTransport | None = None


def _now() -> datetime:
    return datetime.now(UTC)


def _deliver(message: dict[str, Any]) -> None:
    store_id, notification_id = message.get("store_id"), message.get("id")
    body = message.get("body")
    if (
        not isinstance(store_id, str)
        or not STORE_ID.fullmatch(store_id)
        or not isinstance(notification_id, str)
        or not _NOTIFICATION_ID.fullmatch(notification_id)
        or not isinstance(body, dict)
    ):
        raise TypeError("not a notification message")

    store = store_directory().get_store(store_id)
    if store is None or not store.is_active:
        logger.warning("notification dropped", reason="unknown store", store_id=store_id)
        return
    payload = json.dumps(body, separators=(",", ":")).encode()
    now = _now()
    signature: str | None = None
    try:
        signature = Webhook(
            credential_vault().get(store_id, CredentialKind.NOTIFY_SECRET).reveal()
        ).sign(notification_id, now, payload)
    except CredentialNotFoundError:
        signature = None
    except CredentialError as error:
        raise TryLaterError(str(error)) from None
    if signature is None:
        logger.error("notification dropped", reason="no notify secret", store_id=store_id)
        return

    url = store.site_url + NOTIFY_ROUTE
    _check_address(url)
    outcome = _post(
        url,
        payload,
        {
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            HEADER_ID: notification_id,
            HEADER_TIMESTAMP: str(int(now.timestamp())),
            HEADER_SIGNATURE: signature,
        },
    )
    if outcome not in _OK:
        raise TryLaterError(f"the store answered {outcome}")
    logger.info(
        "notification delivered", store_id=store_id, notification_id=notification_id, status=outcome
    )


def _post(url: str, payload: bytes, headers: dict[str, str]) -> int | str:
    """POST once. The HTTP status, or the kind of failure when no answer came.

    Neither the answer's body nor the exception is kept: both can quote the request.
    """
    try:
        with httpx.Client(
            timeout=TIMEOUT, follow_redirects=False, trust_env=False, transport=_transport
        ) as client:
            return client.post(url, content=payload, headers=headers).status_code
    except httpx.TimeoutException:
        return "nothing in time"
    except httpx.HTTPError as error:
        return f"nothing ({type(error).__name__})"


def _check_address(url: str) -> None:
    """Refuse to send to an address that is not on the public internet."""
    if local_stores_allowed():
        return
    host = urlsplit(url).hostname or ""
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        raise TryLaterError("the store's host does not resolve") from None
    # An IPv6 address can come with a zone ("fe80::1%eth0"), which is never public anyway.
    addresses = {ipaddress.ip_address(str(info[4][0]).partition("%")[0]) for info in found}
    if not addresses or not all(address.is_global for address in addresses):
        raise TryLaterError("the store's host is not a public address")


@logger.inject_lambda_context
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    return guarded(
        lambda: queues.consume(
            event, context, _deliver, queue=queues.NOTIFICATIONS, reserve=TIME_FOR_ONE
        ),
        safe=(StoreError,),
    )
