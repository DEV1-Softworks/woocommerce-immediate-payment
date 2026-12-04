"""Charges: what a buyer owes for one order, and what Pey gave us to collect it with.

Items of the single table:

- ``ORDER#<store id>#<order id>`` / ``ORDER``: the charge of an order. It is written once,
  with a condition, and that write is what makes charge creation idempotent: whoever loses
  the race for it finds the winner's charge and never calls Pey.
- ``CHARGE#<charge id>`` / ``CHARGE``: the charge, with its instruments.

**One order, one charge.** A charge is never replaced by another one. When it expires it is
discarded and the buyer starts over with a new order.

**A charge has instruments.** An instrument is one thing the buyer can pay with: a CoDi QR,
a push request to a phone, or a payment link. Switching method adds an instrument (or goes
back to one that is still good) and keeps the charge. Pey cannot cancel anything, so an
instrument that was shown stays payable until it expires, and a payment through any of them
pays the same charge.

**Pey is called once per instrument.** The instrument is recorded as ``creating`` before
Pey is called and the outcome is recorded afterwards. If the function dies in between, the
instrument is left ``creating``; after ``CREATION_TIMEOUT`` it is declared failed with its
outcome unknown, and it is never sent again. Every write to a charge carries the version it
was read at, so two requests cannot both add an instrument.

**Statuses.** ``pending``: waiting for a payment. ``failed``: no instrument could be created
yet; the buyer can try a method again. ``paid``, ``expired`` and ``amount_mismatch`` are
final. A charge is closed by ``record_payment`` or ``expire``, each one transaction that
only succeeds if the charge is still as it was read, and nothing reopens it.

**Payments.** ``CHARGE#<charge id>`` / ``PAYMENT#<transaction id>``: a Pey transaction that
was confirmed as paid for this charge, written once, with what it did: ``applied`` (it paid
the charge), ``amount_mismatch``, ``duplicate`` (the charge was already closed by another
payment) or ``late`` (the charge had expired). Only the first kind pays an order.
"""

import os
import re
import secrets
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import TYPE_CHECKING, Any

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.config import Config
from botocore.exceptions import ClientError

from cobro_inmediato.credentials import TABLE_NAME_VARIABLE
from pey_client import MIN_EXPIRATION_SECONDS

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

STATUS_PENDING = "pending"
STATUS_PAID = "paid"
STATUS_EXPIRED = "expired"
STATUS_FAILED = "failed"
STATUS_AMOUNT_MISMATCH = "amount_mismatch"
# The statuses in which a charge can still get an instrument or a payment.
OPEN_STATUSES = (STATUS_PENDING, STATUS_FAILED)

METHOD_QR = "qr"
METHOD_PUSH = "push"
METHOD_LINK = "link"
METHODS = (METHOD_QR, METHOD_PUSH, METHOD_LINK)

STATE_CREATING = "creating"
STATE_ACTIVE = "active"
STATE_FAILED = "failed"

# How long an instrument can be paid. Pey's minimum, on purpose: a QR can be paid more than
# once until it expires, so the shortest life is the smallest window for a second payment.
INSTRUMENT_LIFETIME = timedelta(seconds=MIN_EXPIRATION_SECONDS)
# Longer than the function that calls Pey can run. Past it, a ``creating`` instrument
# belongs to an invocation that died.
CREATION_TIMEOUT = timedelta(seconds=60)
# Each instrument is one POST to Pey, and a push is a message on somebody's phone.
MAX_INSTRUMENTS = 5
# After this long a charge takes no new instrument, so it cannot be kept open forever.
SWITCH_WINDOW = timedelta(minutes=20)
# An instrument with less than this left is not worth going back to.
REUSE_MARGIN = timedelta(seconds=60)

# What recording a payment did to its charge.
PAYMENT_APPLIED = "applied"
PAYMENT_AMOUNT_MISMATCH = "amount_mismatch"
PAYMENT_DUPLICATE = "duplicate"
PAYMENT_LATE = "late"

# Failures of an instrument whose request may have reached Pey all the same.
FAILURE_OUTCOME_UNKNOWN = "pey_outcome_unknown"
FAILURE_ABANDONED = "abandoned"

CHARGE_ID = re.compile(r"ch_[0-9a-f]{32}")
ORDER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

# The sparse index that lists open charges by expiry, for the sweeper.
OPEN_INDEX_PARTITION = "CHARGE#OPEN"

_serializer = TypeSerializer()
_deserializer = TypeDeserializer()


# How often a write that lost to a concurrent one is tried again from a fresh read.
_WRITE_ATTEMPTS = 4


class ChargeChangedError(Exception):
    """The charge was changed, or closed, since it was read. Read it again."""


@dataclass(frozen=True, slots=True)
class Payment:
    """A Pey transaction that Pey itself reported as paid.

    ``amount_centavos`` is what the payer paid towards the charge, without tip or fee.
    ``outcome`` is empty until the payment is recorded.
    """

    transaction_id: str
    amount_centavos: int
    paid_at: datetime | None = None
    # Banxico's tracking key, which is what a merchant needs to find or return a payment.
    tracking_key: str | None = None
    outcome: str = ""


@dataclass(frozen=True, slots=True)
class Instrument:
    """One way to pay a charge, and what became of creating it at Pey."""

    number: int
    method: str
    state: str
    started_at: datetime
    expires_at: datetime | None = None
    # A QR: Banxico's IDC and the text the QR image encodes.
    qr_id: str | None = None
    qr_string: str | None = None
    # A push request: the transaction that its payment will be.
    transaction_id: str | None = None
    phone_last4: str | None = None
    link_id: str | None = None
    link_url: str | None = None
    failure: str | None = None

    def is_live(self, now: datetime, *, margin: timedelta = timedelta(0)) -> bool:
        """Whether the buyer can still pay with it, for at least ``margin`` more."""
        return (
            self.state == STATE_ACTIVE
            and self.expires_at is not None
            and self.expires_at - margin > now
        )

    def may_reach_a_phone(self, now: datetime) -> bool:
        """Whether a push request may still be waiting on the buyer's phone.

        True for a live push, and also for one whose creation is unfinished or ended with
        its outcome unknown: Pey may have sent it even though we never heard back.
        """
        if self.method != METHOD_PUSH:
            return False
        if self.state == STATE_ACTIVE:
            return self.is_live(now)
        unknown = self.state == STATE_CREATING or self.failure in (
            FAILURE_OUTCOME_UNKNOWN,
            FAILURE_ABANDONED,
        )
        return unknown and self.started_at + CREATION_TIMEOUT + INSTRUMENT_LIFETIME > now


@dataclass(frozen=True, slots=True)
class Charge:
    charge_id: str
    store_id: str
    order_id: str
    order_key_hash: str
    amount_centavos: int
    concept: str
    status: str
    # The number of the instrument the buyer is looking at; 0 when none was ever created.
    current: int
    instruments: tuple[Instrument, ...]
    expires_at: datetime
    created_at: datetime
    version: int = 1
    # Set when the charge is closed: when, and by which transaction if a payment closed it.
    closed_at: datetime | None = None
    closing_transaction_id: str | None = None

    @classmethod
    def start(
        cls,
        *,
        store_id: str,
        order_id: str,
        order_key_hash: str,
        amount_centavos: int,
        concept: str,
        method: str,
        phone_last4: str | None,
        now: datetime,
    ) -> "Charge":
        """A new charge whose first instrument is about to be asked of Pey."""
        now = _whole_seconds(now)
        return cls(
            charge_id=f"ch_{secrets.token_hex(16)}",
            store_id=store_id,
            order_id=order_id,
            order_key_hash=order_key_hash,
            amount_centavos=amount_centavos,
            concept=concept,
            status=STATUS_PENDING,
            current=0,
            instruments=(
                Instrument(
                    number=1,
                    method=method,
                    state=STATE_CREATING,
                    started_at=now,
                    phone_last4=phone_last4,
                ),
            ),
            # Until an instrument exists, the charge lives as long as one would.
            expires_at=now + INSTRUMENT_LIFETIME,
            created_at=now,
        )

    # --- Reading -------------------------------------------------------------

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES

    @property
    def current_instrument(self) -> Instrument | None:
        return self.instrument(self.current)

    @property
    def latest(self) -> Instrument:
        return self.instruments[-1]

    def instrument(self, number: int) -> Instrument | None:
        return next((i for i in self.instruments if i.number == number), None)

    def being_created(self, now: datetime) -> Instrument | None:
        """The instrument an invocation is asking Pey for right now, if any."""
        latest = self.latest
        fresh = latest.started_at + CREATION_TIMEOUT > now
        return latest if latest.state == STATE_CREATING and fresh else None

    def abandoned(self, now: datetime) -> Instrument | None:
        """A ``creating`` instrument whose invocation is certainly gone, if any."""
        latest = self.latest
        fresh = latest.started_at + CREATION_TIMEOUT > now
        return latest if latest.state == STATE_CREATING and not fresh else None

    def accepts_instruments(self, now: datetime) -> bool:
        """Whether the buyer may still switch method or try again."""
        return self.is_open and now < self.expires_at and now < self.created_at + SWITCH_WINDOW

    def reusable(self, method: str, now: datetime) -> Instrument | None:
        """An instrument of this method that the buyer can go back to, newest first.

        A payment link never expires at Pey, so an old link is always the one to reuse:
        creating a second one would leave two that can be paid.
        """
        for instrument in reversed(self.instruments):
            if instrument.method != method or instrument.state != STATE_ACTIVE:
                continue
            if method == METHOD_LINK or instrument.is_live(now, margin=REUSE_MARGIN):
                return instrument
        return None

    def push_that_may_reach_a_phone(self, now: datetime) -> Instrument | None:
        return next((i for i in reversed(self.instruments) if i.may_reach_a_phone(now)), None)

    # --- Changing (each returns the charge as it should be saved) -------------

    def adding(self, method: str, *, phone_last4: str | None, now: datetime) -> "Charge":
        """With one more instrument, about to be asked of Pey."""
        instrument = Instrument(
            number=len(self.instruments) + 1,
            method=method,
            state=STATE_CREATING,
            started_at=_whole_seconds(now),
            phone_last4=phone_last4,
        )
        return replace(self, instruments=(*self.instruments, instrument))

    def created(self, number: int, *, expires_at: datetime, **ids: str) -> "Charge":
        """With that instrument created at Pey: it becomes the current one."""
        expires_at = _whole_seconds(expires_at)
        return replace(
            self._with(number, state=STATE_ACTIVE, expires_at=expires_at, **ids),
            status=STATUS_PENDING,
            current=number,
            expires_at=max(self.expires_at, expires_at),
        )

    def not_created(self, number: int, failure: str) -> "Charge":
        """With that instrument failed. A charge with nothing to pay with is ``failed``."""
        return replace(
            self._with(number, state=STATE_FAILED, failure=failure),
            status=STATUS_PENDING if self.current else STATUS_FAILED,
        )

    def back_to(self, number: int, *, now: datetime) -> "Charge":
        """With an earlier instrument as the current one again."""
        instrument = self.instrument(number)
        if instrument is None or instrument.state != STATE_ACTIVE:
            raise ValueError("only a created instrument can be the current one")
        changed = self
        if instrument.method == METHOD_LINK and not instrument.is_live(now, margin=REUSE_MARGIN):
            # Pey still honours the link; give the buyer a full life to use it.
            changed = self._with(number, expires_at=_whole_seconds(now) + INSTRUMENT_LIFETIME)
        latest_expiry = max(i.expires_at or self.created_at for i in changed.instruments)
        return replace(changed, current=number, expires_at=max(self.expires_at, latest_expiry))

    def _with(self, number: int, **changes: Any) -> "Charge":
        if self.instrument(number) is None:
            raise ValueError("the charge has no such instrument")
        return replace(
            self,
            instruments=tuple(
                replace(i, **changes) if i.number == number else i for i in self.instruments
            ),
        )


class ChargeBook:
    """Stores charges. Every write is conditional; nothing here calls Pey."""

    def __init__(self, *, table_name: str, dynamodb: "DynamoDBClient") -> None:
        self._table_name = table_name
        self._dynamodb = dynamodb

    def open(self, charge: Charge) -> bool:
        """Record a new charge as the charge of its order. False if the order has one.

        One transaction: the order's claim and the charge are written together or not at
        all. This is the only way a charge comes to exist.
        """
        try:
            self._dynamodb.transact_write_items(
                TransactItems=[
                    {
                        "Put": {
                            "TableName": self._table_name,
                            "Item": {
                                **_order_key(charge.store_id, charge.order_id),
                                "charge_id": {"S": charge.charge_id},
                                "created_at": {"S": _iso(charge.created_at)},
                            },
                            "ConditionExpression": "attribute_not_exists(pk)",
                        }
                    },
                    {
                        "Put": {
                            "TableName": self._table_name,
                            "Item": _item(charge),
                            "ConditionExpression": "attribute_not_exists(pk)",
                        }
                    },
                ]
            )
        except ClientError as error:
            if not _is_condition_failure(error):
                raise
            return False
        return True

    def for_order(self, store_id: str, order_id: str) -> Charge | None:
        found = self._dynamodb.get_item(
            TableName=self._table_name, Key=_order_key(store_id, order_id), ConsistentRead=True
        )
        claim = found.get("Item")
        return None if claim is None else self.get(claim["charge_id"]["S"])

    def get(self, charge_id: str) -> Charge | None:
        if not CHARGE_ID.fullmatch(charge_id):
            return None
        found = self._dynamodb.get_item(
            TableName=self._table_name, Key=_charge_key(charge_id), ConsistentRead=True
        )
        item = found.get("Item")
        return None if item is None else _charge(item)

    def save(self, read: Charge, changed: Charge) -> Charge:
        """Write ``changed`` over the charge that was ``read``, if nobody got there first.

        Raises ``ChargeChangedError`` when the charge is no longer at the version that was
        read, or is no longer open: a paid or expired charge is never touched from here.
        """
        saved = replace(changed, version=read.version + 1)
        item = _item(saved)
        mutable = ("status", "current", "instruments", "expires_at", "version", "updated_at")
        names = {f"#{name}": name for name in mutable}
        values = {f":{name}": item[name] for name in mutable}
        update = "SET " + ", ".join(f"#{name} = :{name}" for name in mutable)
        if saved.is_open:
            update += ", gsi1pk = :gsi1pk, gsi1sk = :gsi1sk"
            values |= {":gsi1pk": item["gsi1pk"], ":gsi1sk": item["gsi1sk"]}
        try:
            self._dynamodb.update_item(
                TableName=self._table_name,
                Key=_charge_key(read.charge_id),
                UpdateExpression=update,
                ConditionExpression="#version = :read AND #status IN (:pending, :failed)",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues={
                    **values,
                    ":read": {"N": str(read.version)},
                    ":pending": {"S": STATUS_PENDING},
                    ":failed": {"S": STATUS_FAILED},
                },
            )
        except ClientError as error:
            if not _is_condition_failure(error):
                raise
        else:
            return saved
        raise ChargeChangedError

    # --- Closing a charge -----------------------------------------------------

    def record_payment(
        self, charge_id: str, payment: Payment, *, now: datetime
    ) -> tuple[Charge, Payment, bool]:
        """Record a confirmed payment of a charge, and close the charge if it was open.

        Returns the charge as it is afterwards, the payment with what it did, and whether
        this call is the one that recorded it. A transaction is recorded once: asking again
        returns what was recorded the first time, which makes redelivered webhooks and
        overlapping sweeps harmless.

        The payment and the change to the charge are one DynamoDB transaction, conditional
        on the charge being as it was read, so a payment and an expiry (or two payments)
        that race are applied one after the other, never both to an open charge.
        """
        for _ in range(_WRITE_ATTEMPTS):
            charge = self.get(charge_id)
            if charge is None:
                raise LookupError("no such charge")
            known = self.payment(charge_id, payment.transaction_id)
            if known is not None:
                return charge, known, False
            recorded = replace(payment, outcome=_outcome(charge, payment))
            if self._write_payment(charge, recorded, now):
                return self.get(charge_id) or charge, recorded, True
        raise ChargeChangedError

    def expire(self, charge: Charge, *, now: datetime) -> Charge | None:
        """Close an open charge as expired. ``None`` if it changed since it was read.

        The caller must have asked Pey first whether the charge was paid: this only
        guarantees that nothing happened to the charge in between.
        """
        closed = replace(
            charge, status=STATUS_EXPIRED, closed_at=_whole_seconds(now), version=charge.version + 1
        )
        try:
            self._dynamodb.update_item(**self._closing(charge, closed))
        except ClientError as error:
            if not _is_condition_failure(error):
                raise
            return None
        return closed

    def payment(self, charge_id: str, transaction_id: str) -> Payment | None:
        found = self._dynamodb.get_item(
            TableName=self._table_name,
            Key=_payment_key(charge_id, transaction_id),
            ConsistentRead=True,
        )
        item = found.get("Item")
        return None if item is None else _payment(item)

    def payments(self, charge_id: str) -> list[Payment]:
        """Every payment recorded for a charge, in no particular order."""
        found = self._dynamodb.query(
            TableName=self._table_name,
            KeyConditionExpression="pk = :pk AND begins_with(sk, :payments)",
            ExpressionAttributeValues={
                ":pk": _charge_key(charge_id)["pk"],
                ":payments": {"S": "PAYMENT#"},
            },
            ConsistentRead=True,
        )
        return [_payment(item) for item in found["Items"]]

    def open_charge_ids(self, *, limit: int) -> list[str]:
        """Open charges, the one that expires first at the head of the list."""
        found = self._dynamodb.query(
            TableName=self._table_name,
            IndexName="gsi1",
            KeyConditionExpression="gsi1pk = :open",
            ExpressionAttributeValues={":open": {"S": OPEN_INDEX_PARTITION}},
            Limit=limit,
        )
        return [item["pk"]["S"].removeprefix("CHARGE#") for item in found["Items"]]

    def _write_payment(self, charge: Charge, payment: Payment, now: datetime) -> bool:
        record: dict[str, Any] = {
            "Put": {
                "TableName": self._table_name,
                "Item": _payment_item(charge.charge_id, payment, now),
                "ConditionExpression": "attribute_not_exists(pk)",
            }
        }
        if charge.is_open:
            closed = replace(
                charge,
                status=(
                    STATUS_PAID if payment.outcome == PAYMENT_APPLIED else STATUS_AMOUNT_MISMATCH
                ),
                closed_at=_whole_seconds(now),
                closing_transaction_id=payment.transaction_id,
                version=charge.version + 1,
            )
            charge_part: dict[str, Any] = {"Update": self._closing(charge, closed)}
        else:
            # The charge is not changed, but the payment was judged against this status.
            charge_part = {
                "ConditionCheck": {
                    "TableName": self._table_name,
                    "Key": _charge_key(charge.charge_id),
                    "ConditionExpression": "#version = :read",
                    "ExpressionAttributeNames": {"#version": "version"},
                    "ExpressionAttributeValues": {":read": {"N": str(charge.version)}},
                }
            }
        try:
            self._dynamodb.transact_write_items(TransactItems=[record, charge_part])  # type: ignore[list-item]
        except ClientError as error:
            if not _is_condition_failure(error):
                raise
            return False
        return True

    def _closing(self, read: Charge, closed: Charge) -> dict[str, Any]:
        """The update that closes a charge: only if it is still open and as it was read."""
        update = (
            "SET #status = :status, #version = :version, closed_at = :closed_at, "
            "updated_at = :closed_at"
        )
        values: dict[str, Any] = {
            ":status": {"S": closed.status},
            ":version": {"N": str(closed.version)},
            ":closed_at": {"S": _iso(closed.closed_at or datetime.now(UTC))},
            ":read": {"N": str(read.version)},
            ":pending": {"S": STATUS_PENDING},
            ":failed": {"S": STATUS_FAILED},
        }
        if closed.closing_transaction_id is not None:
            update += ", closing_transaction_id = :transaction"
            values[":transaction"] = {"S": closed.closing_transaction_id}
        return {
            "TableName": self._table_name,
            "Key": _charge_key(read.charge_id),
            # Out of the index of open charges: the sweeper has nothing more to do with it.
            "UpdateExpression": update + " REMOVE gsi1pk, gsi1sk",
            "ConditionExpression": "#version = :read AND #status IN (:pending, :failed)",
            "ExpressionAttributeNames": {"#status": "status", "#version": "version"},
            "ExpressionAttributeValues": values,
        }


def _outcome(charge: Charge, payment: Payment) -> str:
    """What a payment does to a charge in the state it was read in."""
    if charge.is_open:
        same = payment.amount_centavos == charge.amount_centavos
        return PAYMENT_APPLIED if same else PAYMENT_AMOUNT_MISMATCH
    return PAYMENT_LATE if charge.status == STATUS_EXPIRED else PAYMENT_DUPLICATE


@cache
def charge_book() -> ChargeBook:
    """The book of this deployment's table. The client is reused between invocations."""
    return ChargeBook(
        table_name=os.environ[TABLE_NAME_VARIABLE],
        dynamodb=boto3.client(
            "dynamodb", config=Config(retries={"mode": "standard", "max_attempts": 3})
        ),
    )


# --- Items -------------------------------------------------------------------


def _order_key(store_id: str, order_id: str) -> dict[str, Any]:
    return {"pk": {"S": f"ORDER#{store_id}#{order_id}"}, "sk": {"S": "ORDER"}}


def _charge_key(charge_id: str) -> dict[str, Any]:
    return {"pk": {"S": f"CHARGE#{charge_id}"}, "sk": {"S": "CHARGE"}}


def _payment_key(charge_id: str, transaction_id: str) -> dict[str, Any]:
    return {"pk": {"S": f"CHARGE#{charge_id}"}, "sk": {"S": f"PAYMENT#{transaction_id}"}}


def _payment_item(charge_id: str, payment: Payment, now: datetime) -> dict[str, Any]:
    item: dict[str, Any] = {
        **_payment_key(charge_id, payment.transaction_id),
        "amount_centavos": {"N": str(payment.amount_centavos)},
        "outcome": {"S": payment.outcome},
        "recorded_at": {"S": _iso(now)},
    }
    if payment.paid_at is not None:
        item["paid_at"] = {"S": _iso(payment.paid_at)}
    if payment.tracking_key is not None:
        item["tracking_key"] = {"S": payment.tracking_key}
    return item


def _payment(item: dict[str, Any]) -> Payment:
    paid_at = item.get("paid_at", {}).get("S")
    return Payment(
        transaction_id=item["sk"]["S"].removeprefix("PAYMENT#"),
        amount_centavos=int(item["amount_centavos"]["N"]),
        paid_at=None if paid_at is None else datetime.fromisoformat(paid_at),
        tracking_key=item.get("tracking_key", {}).get("S"),
        outcome=item["outcome"]["S"],
    )


def _item(charge: Charge) -> dict[str, Any]:
    expires = int(charge.expires_at.timestamp())
    item: dict[str, Any] = {
        **_charge_key(charge.charge_id),
        "store_id": {"S": charge.store_id},
        "order_id": {"S": charge.order_id},
        "order_key_hash": {"S": charge.order_key_hash},
        "amount_centavos": {"N": str(charge.amount_centavos)},
        "concept": {"S": charge.concept},
        "status": {"S": charge.status},
        "current": {"N": str(charge.current)},
        "instruments": _serializer.serialize([_instrument_map(i) for i in charge.instruments]),
        "expires_at": {"N": str(expires)},
        "created_at": {"S": _iso(charge.created_at)},
        "updated_at": {"S": _iso(datetime.now(UTC))},
        "version": {"N": str(charge.version)},
    }
    if charge.is_open:
        item["gsi1pk"] = {"S": OPEN_INDEX_PARTITION}
        item["gsi1sk"] = {"S": f"{expires:012d}#{charge.charge_id}"}
    if charge.closed_at is not None:
        item["closed_at"] = {"S": _iso(charge.closed_at)}
    if charge.closing_transaction_id is not None:
        item["closing_transaction_id"] = {"S": charge.closing_transaction_id}
    return item


def _charge(item: dict[str, Any]) -> Charge:
    instruments = _deserializer.deserialize(item["instruments"])
    closed_at = item.get("closed_at", {}).get("S")
    return Charge(
        charge_id=item["pk"]["S"].removeprefix("CHARGE#"),
        store_id=item["store_id"]["S"],
        order_id=item["order_id"]["S"],
        order_key_hash=item["order_key_hash"]["S"],
        amount_centavos=int(item["amount_centavos"]["N"]),
        concept=item["concept"]["S"],
        status=item["status"]["S"],
        current=int(item["current"]["N"]),
        instruments=tuple(_instrument(fields) for fields in instruments),
        expires_at=datetime.fromtimestamp(int(item["expires_at"]["N"]), UTC),
        created_at=datetime.fromisoformat(item["created_at"]["S"]),
        version=int(item["version"]["N"]),
        closed_at=None if closed_at is None else datetime.fromisoformat(closed_at),
        closing_transaction_id=item.get("closing_transaction_id", {}).get("S"),
    )


_INSTRUMENT_TEXT = (
    "qr_id",
    "qr_string",
    "transaction_id",
    "phone_last4",
    "link_id",
    "link_url",
    "failure",
)


def _instrument_map(instrument: Instrument) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "number": instrument.number,
        "method": instrument.method,
        "state": instrument.state,
        "started_at": _iso(instrument.started_at),
    }
    if instrument.expires_at is not None:
        fields["expires_at"] = _iso(instrument.expires_at)
    for name in _INSTRUMENT_TEXT:
        value = getattr(instrument, name)
        if value is not None:
            fields[name] = value
    return fields


def _instrument(fields: dict[str, Any]) -> Instrument:
    expires_at = fields.get("expires_at")
    return Instrument(
        number=int(fields["number"]),
        method=str(fields["method"]),
        state=str(fields["state"]),
        started_at=datetime.fromisoformat(fields["started_at"]),
        expires_at=None if expires_at is None else datetime.fromisoformat(expires_at),
        **{name: fields.get(name) for name in _INSTRUMENT_TEXT},
    )


def _is_condition_failure(error: ClientError) -> bool:
    code = error.response.get("Error", {}).get("Code")
    if code == "ConditionalCheckFailedException":
        return True
    reasons: Any = error.response.get("CancellationReasons") or []
    return code == "TransactionCanceledException" and any(
        reason.get("Code") == "ConditionalCheckFailed" for reason in reasons
    )


def _whole_seconds(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(microsecond=0)


def _iso(moment: datetime) -> str:
    return _whole_seconds(moment).isoformat(timespec="seconds")
