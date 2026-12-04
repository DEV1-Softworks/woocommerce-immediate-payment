"""Deciding what happened to a charge, by asking Pey, and telling its store.

Nothing in here believes a webhook. A webhook, or the sweeper's clock, is only a reason to
ask Pey: ``GET /transaction/{id}`` for a transaction, the transactions of a QR, or a payment
link with its payments. What Pey answers with the store's own API key is what counts, and
three things must hold before a payment touches a charge:

1. Pey says the transaction is ``PAID``.
2. It belongs to the charge: it carries the charge's id in the metadata we attached when we
   created the instrument, the charge is this store's, and the transaction agrees with the
   instrument it claims to come from (a QR payment is one of the transactions Pey lists for
   that QR, a push payment is the transaction Pey announced when the request was sent).
3. Its amount is the charge's amount. Otherwise the charge becomes ``amount_mismatch``.

A charge is closed once (``ChargeBook.record_payment`` and ``expire``). A payment that
arrives for a charge that is already closed is recorded as ``duplicate`` or ``late`` and
reported to the store as an extra payment; it never pays an order. An open charge is only
expired after Pey was asked about every instrument it has, and ``EXPIRY_GRACE`` after its
time ran out. The one exception is ``give_up``: a charge that Pey could not be asked about
for ``GIVE_UP_AFTER`` (the store's key stopped working, say) is expired unverified, loudly,
so that it does not stay open for ever.

Every outcome is put on the notifications queue with an id that is the same each time the
same outcome is reached, so that a store can tell a repetition from news.
"""

from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from aws_lambda_powertools import Logger

from cobro_inmediato import queues
from cobro_inmediato.charges import (
    METHOD_LINK,
    METHOD_PUSH,
    METHOD_QR,
    PAYMENT_AMOUNT_MISMATCH,
    PAYMENT_APPLIED,
    STATE_ACTIVE,
    Charge,
    ChargeBook,
    Instrument,
    Payment,
)
from pey_client import (
    PAYABLE_CODI_PUSH,
    PAYABLE_CODI_QR,
    PAYABLE_PAYMENT_LINK,
    PaymentLinkDetails,
    PeyClient,
    PeyForbiddenError,
    PeyNotFoundError,
    PeyValidationError,
    Transaction,
    from_centavos,
)

logger = Logger(child=True)

# How long after its expiry a charge is left open. Pey's clock is not ours, a payment made
# in the last second takes a moment to show, and a push whose creation was never answered
# may live a minute longer than we assumed.
EXPIRY_GRACE = timedelta(seconds=90)
# How long a charge is kept open when Pey cannot be asked about it at all.
GIVE_UP_AFTER = timedelta(hours=24)
# A QR lists 20 transactions per page. More pages than this for one charge is not a buyer.
MAX_QR_PAGES = 5

EVENT_PAID = "charge.paid"
EVENT_EXPIRED = "charge.expired"
EVENT_AMOUNT_MISMATCH = "charge.amount_mismatch"
EVENT_EXTRA_PAYMENT = "charge.extra_payment"

# What happened, for the logs of whoever asked.
NOT_PAID = "not_paid"
NOT_OURS = "not_ours"

# Why a charge expired without Pey having been asked.
REASON_UNVERIFIED = "unverified"

_PAYABLE_TYPES = {
    METHOD_QR: PAYABLE_CODI_QR,
    METHOD_PUSH: PAYABLE_CODI_PUSH,
    METHOD_LINK: PAYABLE_PAYMENT_LINK,
}

Send = Callable[[str, dict[str, Any]], None]
_MAX_NUMBER_DIGITS = 3


class Confirmation:
    """Confirms payments and expires charges for one store, through one Pey client."""

    def __init__(
        self, *, pey: PeyClient, book: ChargeBook, store_id: str, send: Send = queues.send
    ) -> None:
        self._pey = pey
        self._book = book
        self._store_id = store_id
        self._send = send

    # --- A reason to ask: Pey's webhooks ----------------------------------------

    def transaction(self, transaction_id: str, *, now: datetime) -> str:
        """Pey said a QR or a push request was paid with this transaction. Check it."""
        try:
            transaction = self._pey.get_transaction(transaction_id)
        except (PeyNotFoundError, PeyValidationError):
            # Not a transaction of this store's key, whatever the webhook claimed.
            return NOT_OURS
        if not transaction.is_paid:
            return NOT_PAID
        charge = self._book.get(transaction.external_metadata.get("charge_id", ""))
        if charge is None or not self._is_of(charge, transaction):
            return NOT_OURS
        return self._settle(charge.charge_id, _payment(transaction), now=now)

    def payment_link(self, link_id: str, *, now: datetime) -> str:
        """Pey said a payment link changed. Check every payment it lists."""
        try:
            link = self._pey.get_payment_link(link_id)
        except (PeyNotFoundError, PeyForbiddenError, PeyValidationError):
            # Pey answers 403 for a link of another account.
            return NOT_OURS
        charge = self._book.get(link.client_reference_id or "")
        if charge is None or not self._is_link_of(charge, link):
            return NOT_OURS
        outcomes = [
            self._settle(charge.charge_id, payment, now=now)
            for payment in sorted(self._paid_through_link(link), key=_when_paid)
        ]
        return outcomes[0] if outcomes else NOT_PAID

    # --- A reason to ask: time ---------------------------------------------------

    def review(self, charge: Charge, *, now: datetime) -> str:
        """Ask Pey about every instrument of an open charge, then expire it if it is time.

        This is what makes a lost or late webhook only a delay, and what lets a charge be
        expired without the risk that it was paid: the expiry happens after the asking, and
        only if the charge did not change in between.
        """
        payments = [
            payment
            for instrument in charge.instruments
            if instrument.state == STATE_ACTIVE
            for payment in self._paid_through(charge, instrument)
        ]
        for payment in sorted(payments, key=_when_paid):
            self._settle(charge.charge_id, payment, now=now)

        fresh = self._book.get(charge.charge_id)
        if fresh is None or not fresh.is_open:
            return "closed" if fresh is None else fresh.status
        overdue = now >= fresh.expires_at + EXPIRY_GRACE
        if not overdue or fresh.being_created(now) is not None:
            return fresh.status
        expired = self._book.expire(fresh, now=now)
        if expired is None:
            # It changed under us: a payment got in. The next review sees what it became.
            return fresh.status
        logger.info("charge expired", charge_id=expired.charge_id, store_id=expired.store_id)
        _notify(self._send, expired, EVENT_EXPIRED, now=now)
        return expired.status

    def _paid_through(self, charge: Charge, instrument: Instrument) -> list[Payment]:
        """The paid transactions Pey holds for one instrument."""
        try:
            return self._ask_about(charge, instrument)
        except PeyNotFoundError:
            pass
        # Pey no longer knows the instrument under this key. Nothing can be paid there.
        logger.error(
            "pey does not know an instrument of a charge",
            charge_id=charge.charge_id,
            store_id=charge.store_id,
            method=instrument.method,
        )
        return []

    def _ask_about(self, charge: Charge, instrument: Instrument) -> list[Payment]:
        if instrument.method == METHOD_QR and instrument.qr_id:
            return [
                _payment(transaction)
                for transaction in self._qr_transactions(instrument.qr_id)
                if transaction.is_paid
                and self._is_of(charge, transaction, listed_under=instrument.qr_id)
            ]
        if instrument.method == METHOD_PUSH and instrument.transaction_id:
            transaction = self._pey.get_transaction(instrument.transaction_id)
            paid = transaction.is_paid and self._is_of(charge, transaction)
            return [_payment(transaction)] if paid else []
        if instrument.method == METHOD_LINK and instrument.link_id:
            return self._paid_through_link(self._pey.get_payment_link(instrument.link_id))
        return []

    def _paid_through_link(self, link: PaymentLinkDetails) -> list[Payment]:
        """The payments of a link, each one confirmed as a transaction of its own."""
        payments: list[Payment] = []
        for listed in link.payments:
            transaction = self._transaction_of(listed.transaction_id)
            if (
                transaction is not None
                and transaction.is_paid
                # Pey listed it under this link; what `payableId` holds is undocumented.
                and transaction.payable_type in (None, PAYABLE_PAYMENT_LINK)
            ):
                payments.append(_payment(transaction))
        return payments

    def _transaction_of(self, transaction_id: str) -> Transaction | None:
        try:
            return self._pey.get_transaction(transaction_id)
        except (PeyNotFoundError, PeyValidationError):
            return None

    def _qr_transactions(self, qr_id: str) -> list[Transaction]:
        found: list[Transaction] = []
        token: str | None = None
        for _ in range(MAX_QR_PAGES):
            page = self._pey.list_qr_transactions(qr_id, next_token=token)
            found.extend(page.items)
            token = page.next_token
            if token is None:
                break
        return found

    # --- Deciding -----------------------------------------------------------------

    def _is_of(
        self, charge: Charge, transaction: Transaction, *, listed_under: str | None = None
    ) -> bool:
        """Whether a transaction Pey returned really is a payment of this charge.

        ``listed_under`` is the QR whose transactions Pey listed it among, when that is how
        it was found.
        """
        metadata = transaction.external_metadata
        instrument = _named_instrument(charge, metadata)
        belongs = (
            charge.store_id == self._store_id
            and metadata.get("charge_id") == charge.charge_id
            and metadata.get("store_id") == self._store_id
            and instrument is not None
            and transaction.payable_type in (None, _PAYABLE_TYPES[instrument.method])
            # A push request is paid by the very transaction Pey announced when we sent it.
            and instrument.transaction_id in (None, transaction.id)
            # A QR is paid through the QR we created. Last, because it may ask Pey.
            and self._came_through(instrument, transaction, listed_under)
        )
        if not belongs:
            logger.error(
                "a paid transaction names a charge it does not belong to",
                charge_id=charge.charge_id,
                store_id=self._store_id,
                transaction_id=transaction.id,
            )
        return belongs

    def _came_through(
        self, instrument: Instrument, transaction: Transaction, listed_under: str | None
    ) -> bool:
        """Whether a QR payment came through the QR of the instrument it names."""
        qr_id = instrument.qr_id
        if instrument.method != METHOD_QR or qr_id is None:
            # Not a QR, or one whose creation was never answered: the metadata is all we have.
            return True
        if qr_id in (listed_under, transaction.payable_id):
            return True
        # TODO(pey-docs): what `payableId` holds for a QR payment is undocumented (known
        # gap 8). When it is not the QR's id, Pey's own list of the QR's transactions says
        # whether this is one of them.
        try:
            return any(listed.id == transaction.id for listed in self._qr_transactions(qr_id))
        except PeyNotFoundError:
            return False

    def _is_link_of(self, charge: Charge, link: PaymentLinkDetails) -> bool:
        """Whether a payment link Pey returned is one this charge created.

        Either we recorded its id when Pey created it, or its creation was never answered
        and the metadata we sent with it names the charge and the instrument.
        """
        if charge.store_id != self._store_id:
            return False
        if any(i.link_id == link.id for i in charge.instruments):
            return True
        instrument = _named_instrument(charge, link.metadata)
        return (
            link.metadata.get("charge_id") == charge.charge_id
            and link.metadata.get("store_id") == self._store_id
            and instrument is not None
            and instrument.method == METHOD_LINK
            and instrument.link_id is None
        )

    def _settle(self, charge_id: str, payment: Payment, *, now: datetime) -> str:
        """Record a confirmed payment and tell the store what it did to the charge."""
        charge, recorded, first_time = self._book.record_payment(charge_id, payment, now=now)
        if first_time:
            logger.info(
                "payment recorded",
                charge_id=charge.charge_id,
                store_id=charge.store_id,
                transaction_id=recorded.transaction_id,
                outcome=recorded.outcome,
            )
        # Sent again when the payment was already known: the first attempt may have died
        # between the table and the queue, and the store ignores what it has seen.
        event = {
            PAYMENT_APPLIED: EVENT_PAID,
            PAYMENT_AMOUNT_MISMATCH: EVENT_AMOUNT_MISMATCH,
        }.get(recorded.outcome, EVENT_EXTRA_PAYMENT)
        _notify(self._send, charge, event, payment=recorded, now=now)
        return recorded.outcome


def give_up(book: ChargeBook, charge: Charge, *, now: datetime, send: Send = queues.send) -> bool:
    """Expire an open charge that Pey could not be asked about for ``GIVE_UP_AFTER``.

    For whoever reviews charges and finds that a store's Pey key no longer works. Nothing
    can be confirmed for that store any more, and its charges would stay open for ever.
    """
    if not charge.is_open or now < charge.expires_at + GIVE_UP_AFTER:
        return False
    expired = book.expire(charge, now=now)
    if expired is None:
        return False
    logger.error(
        "charge expired without an answer from pey",
        charge_id=expired.charge_id,
        store_id=expired.store_id,
    )
    _notify(send, expired, EVENT_EXPIRED, now=now, reason=REASON_UNVERIFIED)
    return True


def _notify(
    send: Send,
    charge: Charge,
    event: str,
    *,
    now: datetime,
    payment: Payment | None = None,
    reason: str | None = None,
) -> None:
    """Queue what the store has to hear. The notifier signs it and delivers it."""
    body: dict[str, Any] = {
        "type": event,
        "charge_id": charge.charge_id,
        "order_id": charge.order_id,
        "order_key_hash": charge.order_key_hash,
        "status": charge.status,
        "amount": str(from_centavos(charge.amount_centavos)),
        "occurred_at": _iso(charge.closed_at or now),
    }
    # One id per outcome of a charge, and one per extra payment.
    notification_id = f"{charge.charge_id}.{event.removeprefix('charge.')}"
    if payment is not None:
        body["payment"] = {
            "transaction_id": payment.transaction_id,
            "amount": str(from_centavos(payment.amount_centavos)),
            "paid_at": None if payment.paid_at is None else _iso(payment.paid_at),
            "tracking_key": payment.tracking_key,
        }
    if event == EVENT_EXTRA_PAYMENT and payment is not None:
        reason = payment.outcome
        notification_id += f".{payment.transaction_id}"
    if reason is not None:
        body["reason"] = reason
    send(queues.NOTIFICATIONS, {"store_id": charge.store_id, "id": notification_id, "body": body})


def _named_instrument(charge: Charge, metadata: Mapping[str, str]) -> Instrument | None:
    """The instrument of the charge that the metadata we sent to Pey names."""
    number = metadata.get("instrument", "")
    if not (number.isascii() and number.isdecimal() and len(number) <= _MAX_NUMBER_DIGITS):
        return None
    return charge.instrument(int(number))


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _payment(transaction: Transaction) -> Payment:
    amount = transaction.amount if transaction.base_amount is None else transaction.base_amount
    return Payment(
        transaction_id=transaction.id,
        amount_centavos=_centavos(amount),
        paid_at=transaction.date_paid,
        tracking_key=transaction.tracking_key,
    )


def _centavos(pesos: Decimal) -> int:
    """Whole centavos. Pey rounds to two decimals; a finer amount is cut, not rounded up."""
    return int(pesos * 100)


def _when_paid(payment: Payment) -> tuple[datetime, str]:
    return (payment.paid_at or datetime.max.replace(tzinfo=UTC), payment.transaction_id)
