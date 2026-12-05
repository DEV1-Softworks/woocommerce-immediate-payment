"""Confirms with Pey what its webhooks announced. Consumes the ``confirmations`` queue.

A message says "Pey announced a payment with this transaction" or "Pey announced a change
of this payment link", for one store. The function decrypts that store's API key, asks Pey,
and lets ``Confirmation`` decide what the answer does to a charge. The webhook's own claims
never get here: only the id to ask about does.

What happens to a message:

- Pey confirms a payment of one of our charges: it is recorded, the charge is closed if it
  was open, and the store is notified. Done.
- The transaction or the link is not this store's, or has nothing to do with a charge of
  ours (a merchant's key also collects payments we never created): dropped.
- Pey cannot be asked right now, or does not show as paid a transaction it announced: the
  message stays on the queue and is tried later, and ends in the dead-letter queue if that
  never changes.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from aws_lambda_powertools import Logger
from aws_lambda_powertools.utilities.typing import LambdaContext

from cobro_inmediato import queues
from cobro_inmediato.api import guarded
from cobro_inmediato.charges import ChargeChangedError, charge_book
from cobro_inmediato.confirmation import NOT_PAID, Confirmation
from cobro_inmediato.credentials import (
    CredentialError,
    CredentialKind,
    CredentialNotFoundError,
    credential_vault,
)
from cobro_inmediato.queues import KIND_LINK, KIND_TRANSACTION, PEY_ID, TryLaterError
from cobro_inmediato.store_auth import STORE_ID
from pey_client import PeyError, create_pey_client

logger = Logger()

# One message is at most a handful of GETs to Pey, each within the client's 15 seconds.
TIME_FOR_ONE = timedelta(seconds=20)


def _now() -> datetime:
    return datetime.now(UTC)


def _confirm(message: dict[str, Any]) -> None:
    kind, store_id, pey_id = message.get("kind"), message.get("store_id"), message.get("id")
    if (
        kind not in (KIND_TRANSACTION, KIND_LINK)
        or not isinstance(store_id, str)
        or not STORE_ID.fullmatch(store_id)
        or not isinstance(pey_id, str)
        or not PEY_ID.fullmatch(pey_id)
    ):
        raise TypeError("not a confirmation message")

    try:
        outcome = _ask_pey(kind, store_id, pey_id)
    except CredentialNotFoundError:
        # The store is gone, or never finished connecting. Nobody to confirm for.
        logger.warning("confirmation dropped", reason="store has no pey key", store_id=store_id)
        return
    except CredentialError as error:
        raise TryLaterError(str(error)) from None
    except PeyError as error:
        # The client's errors name the operation and Pey's error type, never a value.
        raise TryLaterError(str(error)) from None
    except ChargeChangedError:
        raise TryLaterError("the charge kept changing") from None

    logger.info("confirmation done", store_id=store_id, kind=kind, pey_id=pey_id, outcome=outcome)
    if outcome == NOT_PAID and kind == KIND_TRANSACTION:
        # Pey announced it and does not show it as paid: its own systems may not agree yet.
        raise TryLaterError("pey does not show the announced transaction as paid")


def _ask_pey(kind: str, store_id: str, pey_id: str) -> str:
    with create_pey_client(
        credential_vault().get(store_id, CredentialKind.PEY_API_KEY).reveal()
    ) as pey:
        confirmation = Confirmation(pey=pey, book=charge_book(), store_id=store_id)
        if kind == KIND_LINK:
            return confirmation.payment_link(pey_id, now=_now())
        return confirmation.transaction(pey_id, now=_now())


@logger.inject_lambda_context
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    return guarded(
        lambda: queues.consume(
            event, context, _confirm, queue=queues.CONFIRMATIONS, reserve=TIME_FOR_ONE
        )
    )
