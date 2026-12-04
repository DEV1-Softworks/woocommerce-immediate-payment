"""Reviews every open charge once a minute: confirms what was paid, expires what ran out.

Run by a schedule, with no event worth reading. It lists the open charges, the one that
expires first at the head, and for each store decrypts its API key once and asks Pey about
each instrument of each of its charges (``Confirmation.review``). Two things follow:

- A payment whose webhook was lost, late or never configured is found within a minute.
- A charge is expired only after Pey was asked and showed nothing paid. Pey has no event
  for an expired charge, so this is where a charge ends when nobody pays it.

A store whose key Pey rejects, or that Pey limits, is left for the next run without
touching the others. A charge that could not be verified for a whole day is expired all
the same (``confirmation.give_up``), with an error in the log.

Runs may overlap or repeat: everything they do to a charge is a conditional write.
"""

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from aws_lambda_powertools import Logger
from aws_lambda_powertools.utilities.typing import LambdaContext

from cobro_inmediato.api import guarded
from cobro_inmediato.charges import Charge, ChargeBook, ChargeChangedError, charge_book
from cobro_inmediato.confirmation import Confirmation, give_up
from cobro_inmediato.credentials import CredentialError, CredentialKind, credential_vault
from pey_client import PeyAuthError, PeyError, PeyRateLimitError, create_pey_client

logger = Logger()

# The open charges looked at in one run, oldest expiry first. The rest wait a minute.
MAX_CHARGES = 300
# No new charge is reviewed with less than this left: one review is a few GETs to Pey.
TIME_FOR_ONE = timedelta(seconds=40)
# Charges of one store that may fail in a row before the store is left for the next run.
MAX_FAILURES_IN_A_ROW = 3


def _now() -> datetime:
    return datetime.now(UTC)


def _sweep(context: LambdaContext) -> dict[str, int]:
    book, now = charge_book(), _now()
    by_store: dict[str, list[Charge]] = {}
    for charge_id in book.open_charge_ids(limit=MAX_CHARGES):
        charge = book.get(charge_id)
        if charge is not None and charge.is_open:
            by_store.setdefault(charge.store_id, []).append(charge)

    counts: Counter[str] = Counter()
    for store_id, charges in by_store.items():
        counts.update(_sweep_store(book, store_id, charges, context=context, now=now))
    result = dict(counts)
    logger.info("sweep done", stores=len(by_store), charges=result)
    return result


def _sweep_store(
    book: ChargeBook, store_id: str, charges: list[Charge], *, context: LambdaContext, now: datetime
) -> Counter[str]:
    """Review the open charges of one store with one decryption of its key."""
    counts: Counter[str] = Counter()
    unverified: list[Charge] = []
    problem: str | None = None
    try:
        with create_pey_client(
            credential_vault().get(store_id, CredentialKind.PEY_API_KEY).reveal()
        ) as pey:
            confirmation = Confirmation(pey=pey, book=book, store_id=store_id)
            problem = _review_all(confirmation, charges, unverified, counts, context, now)
    except (CredentialError, PeyError) as error:
        # No key, or one a client cannot even be built with: nothing of this store was asked.
        problem, unverified = str(error), list(charges)
        counts["unverified"] += len(charges)

    if problem is not None:
        logger.warning("store left for the next run", store_id=store_id, problem=problem)
    for charge in unverified:
        if give_up(book, charge, now=now):
            counts["given_up"] += 1
    return counts


def _review_all(
    confirmation: Confirmation,
    charges: list[Charge],
    unverified: list[Charge],
    counts: Counter[str],
    context: LambdaContext,
    now: datetime,
) -> str | None:
    """Review each charge. Returns why the rest of the store was left, if it was."""
    failures = 0
    for position, charge in enumerate(charges):
        if context.get_remaining_time_in_millis() < TIME_FOR_ONE.total_seconds() * 1000:
            counts["out_of_time"] += len(charges) - position
            return None
        problem: str | None = None
        stop = False
        try:
            counts[confirmation.review(charge, now=now)] += 1
        except (PeyAuthError, PeyRateLimitError) as error:
            # The key itself is refused or limited: asking about more charges cannot work.
            problem, stop = str(error), True
        except PeyError as error:
            problem = str(error)
        except ChargeChangedError:
            # Busy elsewhere: a payment or a new method. The next run sees the result.
            counts["busy"] += 1
            continue
        if problem is None:
            failures = 0
            continue
        failures += 1
        counts["unverified"] += 1
        unverified.append(charge)
        if stop or failures >= MAX_FAILURES_IN_A_ROW:
            rest = charges[position + 1 :]
            unverified.extend(rest)
            counts["unverified"] += len(rest)
            return problem
        logger.warning("charge not reviewed", charge_id=charge.charge_id, problem=problem)
    return None


@logger.inject_lambda_context
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    return guarded(lambda: dict(_sweep(context)), safe=(CredentialError, PeyError))
