"""Client for the Pey API: CoDi QR, CoDi push, payment links and transaction lookups.

The only code in the project that talks to ``api.pey.mx``. Start from
``create_pey_client``; ``PEY_MODE=fake`` swaps in ``FakePeyClient`` for local work.
"""

from pey_client._validation import (
    MAX_CONCEPT_LENGTH,
    MAX_PUSH_AMOUNT,
    MIN_EXPIRATION_SECONDS,
    normalize_concept,
)
from pey_client.client import PeyClient
from pey_client.errors import (
    PeyApiError,
    PeyAuthError,
    PeyConfigurationError,
    PeyError,
    PeyForbiddenError,
    PeyNotFoundError,
    PeyProtocolError,
    PeyRateLimitError,
    PeyRequestError,
    PeyServerError,
    PeyTransportError,
    PeyValidationError,
)
from pey_client.factory import create_pey_client, pey_mode
from pey_client.fake import FakePayment, FakePaymentError, FakePeyApi, FakePeyClient
from pey_client.models import (
    PAYABLE_CODI_PUSH,
    PAYABLE_CODI_QR,
    PAYABLE_PAYMENT_LINK,
    CodiQr,
    PaymentLink,
    PaymentLinkDetails,
    PaymentLinkPayment,
    PushNotification,
    Transaction,
    TransactionPage,
)
from pey_client.money import from_centavos, to_centavos

__all__ = [
    "MAX_CONCEPT_LENGTH",
    "MAX_PUSH_AMOUNT",
    "MIN_EXPIRATION_SECONDS",
    "PAYABLE_CODI_PUSH",
    "PAYABLE_CODI_QR",
    "PAYABLE_PAYMENT_LINK",
    "CodiQr",
    "FakePayment",
    "FakePaymentError",
    "FakePeyApi",
    "FakePeyClient",
    "PaymentLink",
    "PaymentLinkDetails",
    "PaymentLinkPayment",
    "PeyApiError",
    "PeyAuthError",
    "PeyClient",
    "PeyConfigurationError",
    "PeyError",
    "PeyForbiddenError",
    "PeyNotFoundError",
    "PeyProtocolError",
    "PeyRateLimitError",
    "PeyRequestError",
    "PeyServerError",
    "PeyTransportError",
    "PeyValidationError",
    "PushNotification",
    "Transaction",
    "TransactionPage",
    "create_pey_client",
    "from_centavos",
    "normalize_concept",
    "pey_mode",
    "to_centavos",
]
