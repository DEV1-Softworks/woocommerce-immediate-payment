"""Checks applied to every argument before a request leaves for Pey.

Pey would reject most of these itself, but a rejected POST still spends a call, and some
values (an amount of 0, an expiration of 0) are accepted by Pey with a meaning we never
want. Error messages name the argument and the rule, never the value: a phone number or a
URL must not end up in a log through an exception.

The arguments are typed ``object`` on purpose: they come from JSON sent by a store, so the
type is checked here, at run time, whatever the caller's annotations promise.
"""

import re
import unicodedata
from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from pey_client.errors import PeyConfigurationError, PeyValidationError

# Pey accepts 0 ("never expires"); we never send it, so 360 is the floor.
MIN_EXPIRATION_SECONDS = 360
# TODO(pey-docs): the 40-character limit is documented for QR only and the allowed
# characters are not specified. Plain ASCII, 40 at most, for every method (known gap 13).
MAX_CONCEPT_LENGTH = 40
MAX_PUSH_AMOUNT = Decimal(1_000_000)
MAX_METADATA_PAIRS = 50
MAX_METADATA_KEY_LENGTH = 40
MAX_METADATA_VALUE_LENGTH = 500
MAX_CLIENT_REFERENCE_LENGTH = 255
MAX_URL_LENGTH = 2048
MAX_API_KEY_LENGTH = 512

_CENTAVO = Decimal("0.01")
_REFERENCE = re.compile(r"[0-9]{1,7}")
_PHONE_NUMBER = re.compile(r"[0-9]{10}")
# Ids are interpolated into URL paths. Pey's are ULIDs or Banxico IDCs: letters and digits.
_RESOURCE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_PRINTABLE_ASCII = re.compile(r"[\x20-\x7e]+")
_VISIBLE_ASCII = re.compile(r"[\x21-\x7e]+")
_UNSAFE_IN_URL = re.compile(r"[\x00-\x20\x7f]")


def normalize_concept(text: str) -> str:
    """Turn free text into a concept Pey and the payer's bank will accept.

    Accents are stripped, anything outside printable ASCII is dropped, whitespace is
    collapsed and the result is cut to 40 characters.
    """
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_only = decomposed.encode("ascii", "ignore").decode("ascii")
    cleaned = "".join(char if char.isprintable() else " " for char in ascii_only)
    collapsed = " ".join(cleaned.split())[:MAX_CONCEPT_LENGTH].strip()
    if not collapsed:
        raise PeyValidationError("concept has no usable characters")
    return collapsed


def api_key(value: object) -> str:
    """Refuse a key that cannot be sent as a header value. Never echoes the key."""
    if (
        not isinstance(value, str)
        or len(value) > MAX_API_KEY_LENGTH
        or not _VISIBLE_ASCII.fullmatch(value)
    ):
        raise PeyConfigurationError("the Pey API key is empty or has invalid characters")
    return value


def amount(value: object, *, maximum: Decimal | None = None) -> Decimal:
    """Return the amount with exactly two decimals, as it goes on the wire."""
    if not isinstance(value, Decimal):
        raise PeyValidationError("amount must be a Decimal")
    if not value.is_finite() or value <= 0:
        # 0 would let the payer type any amount into a QR.
        raise PeyValidationError("amount must be greater than 0")
    quantized = value.quantize(_CENTAVO)
    if quantized != value:
        raise PeyValidationError("amount has a fraction of a centavo")
    if maximum is not None and quantized > maximum:
        raise PeyValidationError(f"amount is above the limit of {maximum}")
    return quantized


def expiration(seconds: object) -> int:
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        raise PeyValidationError("expiration must be an int")
    if seconds < MIN_EXPIRATION_SECONDS:
        raise PeyValidationError(f"expiration must be at least {MIN_EXPIRATION_SECONDS} seconds")
    return seconds


def concept(text: object) -> str:
    if (
        not isinstance(text, str)
        or len(text) > MAX_CONCEPT_LENGTH
        or not _PRINTABLE_ASCII.fullmatch(text)
        or not text.strip()
    ):
        raise PeyValidationError(
            f"concept must be 1 to {MAX_CONCEPT_LENGTH} printable ASCII characters"
        )
    return text


def reference(text: object) -> str:
    if not isinstance(text, str) or not _REFERENCE.fullmatch(text):
        raise PeyValidationError("reference must be 1 to 7 digits")
    return text


def phone_number(text: object) -> str:
    if not isinstance(text, str) or not _PHONE_NUMBER.fullmatch(text):
        raise PeyValidationError("phone_number must be exactly 10 digits")
    return text


def https_url(name: str, url: object) -> str:
    if not isinstance(url, str) or len(url) > MAX_URL_LENGTH or _UNSAFE_IN_URL.search(url):
        raise PeyValidationError(f"{name} must be an HTTPS URL")
    try:
        parts = urlsplit(url)
    except ValueError:
        parts = None
    if parts is None or parts.scheme != "https" or not parts.hostname:
        raise PeyValidationError(f"{name} must be an HTTPS URL")
    return url


def client_reference_id(text: object) -> str:
    if not isinstance(text, str) or not 1 <= len(text) <= MAX_CLIENT_REFERENCE_LENGTH:
        raise PeyValidationError(
            f"client_reference_id must be 1 to {MAX_CLIENT_REFERENCE_LENGTH} characters"
        )
    return text


def metadata(pairs: Mapping[Any, Any]) -> dict[str, str]:
    """Pey stores every value as a string, so only strings are accepted here."""
    if len(pairs) > MAX_METADATA_PAIRS:
        raise PeyValidationError(f"metadata holds more than {MAX_METADATA_PAIRS} pairs")
    checked: dict[str, str] = {}
    for key, value in pairs.items():
        if not isinstance(key, str) or not 1 <= len(key) <= MAX_METADATA_KEY_LENGTH:
            raise PeyValidationError(
                f"metadata keys must be 1 to {MAX_METADATA_KEY_LENGTH} characters"
            )
        if not isinstance(value, str) or len(value) > MAX_METADATA_VALUE_LENGTH:
            raise PeyValidationError(
                f"metadata values must be strings of at most {MAX_METADATA_VALUE_LENGTH} characters"
            )
        checked[key] = value
    return checked


def resource_id(name: str, value: object) -> str:
    """Refuse an id that could change the path of the request it is placed in."""
    if not isinstance(value, str) or not _RESOURCE_ID.fullmatch(value):
        raise PeyValidationError(f"{name} is not a valid Pey identifier")
    return value
