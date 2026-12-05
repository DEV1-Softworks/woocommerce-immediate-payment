"""What the Pey API returns, reduced to the fields the backend acts on.

Amounts are ``Decimal`` pesos, exactly as Pey sent them. The payer's CLABE and bank, which
Pey includes in a transaction's metadata, are deliberately left out: nothing here needs
them, and data that is never read cannot leak.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

TRANSACTION_PAID = "PAID"
TRANSACTION_PENDING = "PENDING"

PAYABLE_CODI_QR = "API_CODI_QR"
PAYABLE_CODI_PUSH = "API_CODI_PN"
PAYABLE_PAYMENT_LINK = "PAYMENT_LINK"


@dataclass(frozen=True, slots=True)
class CodiQr:
    """A CoDi QR. ``id`` is the Banxico IDC; ``qr_string`` is what the QR image encodes."""

    id: str
    qr_string: str


@dataclass(frozen=True, slots=True)
class PushNotification:
    """A CoDi payment request sent to a phone.

    ``transaction_id`` tracks its payment. ``codi_id`` is Banxico's folio, kept for support.
    """

    transaction_id: str
    codi_id: str | None = None


@dataclass(frozen=True, slots=True)
class PaymentLink:
    id: str
    url: str


@dataclass(frozen=True, slots=True)
class Transaction:
    """A Pey transaction.

    ``amount`` is the total the payer was charged, tip and fee included. ``base_amount`` is
    what the charge asked for, and is ``None`` when Pey sent no breakdown.
    """

    id: str
    # Pey documents PENDING and PAID. Kept as text so an undocumented status reads as "not
    # paid" instead of failing the lookup.
    status: str
    amount: Decimal
    base_amount: Decimal | None = None
    currency: str | None = None
    payment_method: str | None = None
    payable_type: str | None = None
    payable_id: str | None = None
    date_created: datetime | None = None
    date_paid: datetime | None = None
    tracking_key: str | None = None
    # The metadata sent when the charge was created; Pey returns every value as a string.
    external_metadata: Mapping[str, str] = field(default_factory=dict)

    @property
    def is_paid(self) -> bool:
        return self.status == TRANSACTION_PAID


@dataclass(frozen=True, slots=True)
class TransactionPage:
    """One page of a transaction listing. ``next_token`` is ``None`` on the last page."""

    items: tuple[Transaction, ...]
    next_token: str | None = None


@dataclass(frozen=True, slots=True)
class PaymentLinkPayment:
    """A paid transaction listed inside a payment link."""

    transaction_id: str
    amount: Decimal
    base_amount: Decimal | None = None
    payment_method: str | None = None
    date_paid: datetime | None = None


@dataclass(frozen=True, slots=True)
class PaymentLinkDetails:
    """A payment link and the payments made through it."""

    id: str
    # PENDING, PROCESSING, PARTIAL or PAID.
    status: str
    amount: Decimal
    remaining_amount: Decimal | None = None
    client_reference_id: str | None = None
    metadata: Mapping[str, str] = field(default_factory=dict)
    payments: tuple[PaymentLinkPayment, ...] = ()
