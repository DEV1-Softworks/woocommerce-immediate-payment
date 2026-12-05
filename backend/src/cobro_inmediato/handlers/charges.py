"""Charges: what a store asks the backend to collect for an order. All routes are signed.

- ``POST /v1/charges``: the charge of an order, created if the order has none. Asking again
  for the same order returns the same charge and never calls Pey a second time.
- ``GET /v1/charges/{charge_id}``: the charge as it stands.
- ``POST /v1/charges/{charge_id}/switch-method``: pay the same charge another way, or try
  again after a method failed.

The one rule everything here serves: **Pey is asked for an instrument at most once, and only
by the request that recorded its intention first.** Pey has no idempotency keys and cannot
cancel what it created, so a second POST is a second thing the buyer can pay. The order of
every creating route is therefore fixed: read, record the intention with a conditional
write, call Pey once, record the outcome. A request that loses the conditional write does
not call Pey. An outcome that never arrives is never asked for again.

A buyer's phone number is used once, to send the push request, and only its last four
digits are stored. Nothing here logs it.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from math import ceil
from typing import Any
from urllib.parse import urlsplit

from aws_lambda_powertools import Logger
from aws_lambda_powertools.event_handler import APIGatewayHttpResolver, Response
from aws_lambda_powertools.logging import correlation_paths
from aws_lambda_powertools.utilities.typing import LambdaContext

from cobro_inmediato.api import (
    ApiError,
    error_response,
    guarded,
    json_object,
    json_response,
    signed_request,
)
from cobro_inmediato.charges import (
    CREATION_TIMEOUT,
    FAILURE_ABANDONED,
    FAILURE_OUTCOME_UNKNOWN,
    INSTRUMENT_LIFETIME,
    MAX_INSTRUMENTS,
    METHOD_LINK,
    METHOD_PUSH,
    METHOD_QR,
    METHODS,
    ORDER_ID,
    STATE_ACTIVE,
    STATE_FAILED,
    STATUS_PENDING,
    Charge,
    ChargeBook,
    ChargeChangedError,
    Instrument,
    charge_book,
)
from cobro_inmediato.credentials import (
    CredentialError,
    CredentialKind,
    CredentialNotFoundError,
    CredentialUnreadableError,
    credential_vault,
)
from cobro_inmediato.secret import Secret
from cobro_inmediato.stores import StoreError, store_directory
from pey_client import (
    MAX_PUSH_AMOUNT,
    PeyApiError,
    PeyAuthError,
    PeyClient,
    PeyConfigurationError,
    PeyError,
    PeyForbiddenError,
    PeyProtocolError,
    PeyRateLimitError,
    PeyServerError,
    PeyTransportError,
    PeyValidationError,
    create_pey_client,
    from_centavos,
    normalize_concept,
    to_centavos,
)

logger = Logger()
app = APIGatewayHttpResolver()

MAX_BODY_BYTES = 8 * 1024
MAX_CONCEPT_INPUT = 200
MAX_URL_LENGTH = 2048
# What a creating route asks a caller to wait before asking again.
IN_PROGRESS_RETRY_SECONDS = 2

_AMOUNT = re.compile(r"[0-9]{1,7}\.[0-9]{2}")
_ORDER_KEY_HASH = re.compile(r"[0-9a-f]{64}")
_PHONE = re.compile(r"[0-9]{10}")
_MAX_REFERENCE_DIGITS = 7

# Why an instrument was not created. The first group never reached Pey; Pey refused the
# second; the outcome of ``FAILURE_OUTCOME_UNKNOWN`` is not known and it is never retried.
FAILURE_NOT_SENT = "not_sent"
FAILURE_UNREACHABLE = "pey_unreachable"
FAILURE_KEY_REJECTED = "pey_key_rejected"
FAILURE_RATE_LIMITED = "pey_rate_limited"
FAILURE_REJECTED = "pey_rejected"


@dataclass(frozen=True, slots=True)
class _Wanted:
    """The way the buyer wants to pay, as the request described it."""

    method: str
    phone: str | None = None
    success_url: str | None = None
    back_url: str | None = None

    @property
    def phone_last4(self) -> str | None:
        return None if self.phone is None else self.phone[-4:]


# --- Routes ------------------------------------------------------------------


@app.post("/v1/charges")
def create() -> Response[str]:
    store_id, body = signed_request(app.current_event.raw_event)
    fields = json_object(
        body,
        max_bytes=MAX_BODY_BYTES,
        required=("order_id", "order_key_hash", "amount", "concept", "method"),
        optional=("phone", "success_url", "back_url"),
    )
    order_id = _matching(fields, "order_id", ORDER_ID)
    order_key_hash = _matching(fields, "order_key_hash", _ORDER_KEY_HASH)
    amount_centavos = _amount(fields)
    concept = _concept(fields)
    wanted = _wanted(fields, store_id)

    book, now = charge_book(), _now()
    existing = book.for_order(store_id, order_id)
    if existing is None:
        # Before the order is claimed: a store whose key is gone must not leave a charge.
        api_key = _pey_api_key(store_id)
        charge = Charge.start(
            store_id=store_id,
            order_id=order_id,
            order_key_hash=order_key_hash,
            amount_centavos=amount_centavos,
            concept=concept,
            method=wanted.method,
            phone_last4=wanted.phone_last4,
            now=now,
        )
        if book.open(charge):
            charge = _ask_pey(book, charge, charge.latest, wanted, api_key)
            return json_response(HTTPStatus.CREATED, _view(charge, _now()))
        # Another request claimed the order between the read and the write. It calls Pey;
        # this one does not.
        existing = book.for_order(store_id, order_id)
        if existing is None:
            raise _in_progress()

    existing = _settled(book, existing, now)
    if (existing.amount_centavos, existing.order_key_hash) != (amount_centavos, order_key_hash):
        raise ApiError(
            HTTPStatus.CONFLICT,
            "order_conflict",
            "This order already has a charge for another amount or order key.",
        )
    if existing.being_created(now) is not None:
        raise _in_progress()
    return json_response(HTTPStatus.OK, _view(existing, now))


@app.get("/v1/charges/<charge_id>")
def show(charge_id: str) -> Response[str]:
    store_id, _ = signed_request(app.current_event.raw_event)
    book, now = charge_book(), _now()
    charge = _settled(book, _owned(book, store_id, charge_id), now)
    return json_response(HTTPStatus.OK, _view(charge, now))


@app.post("/v1/charges/<charge_id>/switch-method")
def switch_method(charge_id: str) -> Response[str]:
    store_id, body = signed_request(app.current_event.raw_event)
    fields = json_object(
        body,
        max_bytes=MAX_BODY_BYTES,
        required=("method",),
        optional=("phone", "success_url", "back_url"),
    )
    wanted = _wanted(fields, store_id)

    book, now = charge_book(), _now()
    charge = _settled(book, _owned(book, store_id, charge_id), now)
    if charge.being_created(now) is not None:
        raise _in_progress()
    if not charge.accepts_instruments(now):
        raise ApiError(
            HTTPStatus.CONFLICT, "charge_closed", "This charge no longer takes a payment method."
        )

    earlier = _instrument_to_go_back_to(charge, wanted, now)
    if earlier is not None:
        # Nothing new for the buyer to pay with, so nothing to ask Pey for.
        return json_response(
            HTTPStatus.OK, _view(book.save(charge, charge.back_to(earlier.number, now=now)), now)
        )
    if len(charge.instruments) >= MAX_INSTRUMENTS:
        raise ApiError(
            HTTPStatus.CONFLICT,
            "too_many_attempts",
            "This charge has used every attempt it had. Use a method that is still open.",
        )
    api_key = _pey_api_key(store_id)
    # The intention is recorded first. If another request changed the charge in the
    # meantime this raises, and Pey is not called.
    started = book.save(
        charge, charge.adding(wanted.method, phone_last4=wanted.phone_last4, now=now)
    )
    charge = _ask_pey(book, started, started.latest, wanted, api_key)
    return json_response(HTTPStatus.OK, _view(charge, _now()))


# --- Pey ---------------------------------------------------------------------


def _ask_pey(
    book: ChargeBook, charge: Charge, instrument: Instrument, wanted: _Wanted, api_key: Secret
) -> Charge:
    """Ask Pey for the instrument, once, and record what came of it.

    Only for an instrument this invocation has just recorded as ``creating``.
    """
    metadata = {
        "charge_id": charge.charge_id,
        "store_id": charge.store_id,
        "order_id": charge.order_id,
        "instrument": str(instrument.number),
    }
    ids: dict[str, str] = {}
    failure: str | None = None
    try:
        with create_pey_client(api_key.reveal()) as pey:
            ids = _create(pey, charge, wanted, metadata)
    except PeyError as error:
        failure = _failure(error)
        # A request that could not even be sent is a fault of ours, not of Pey or the buyer.
        report = logger.error if failure == FAILURE_NOT_SENT else logger.warning
        report(
            "instrument not created",
            charge_id=charge.charge_id,
            store_id=charge.store_id,
            method=wanted.method,
            failure=failure,
            pey_error=str(error),
        )
    if failure is not None:
        return book.save(charge, charge.not_created(instrument.number, failure))
    logger.info(
        "instrument created",
        charge_id=charge.charge_id,
        store_id=charge.store_id,
        method=wanted.method,
        instrument=instrument.number,
    )
    # Counted from after Pey answered, so ours never ends before Pey's does.
    expires_at = _now() + INSTRUMENT_LIFETIME
    return book.save(charge, charge.created(instrument.number, expires_at=expires_at, **ids))


def _create(
    pey: PeyClient, charge: Charge, wanted: _Wanted, metadata: dict[str, str]
) -> dict[str, str]:
    """The single POST. Returns the ids to keep, named as ``Instrument`` names them."""
    amount = from_centavos(charge.amount_centavos)
    seconds = int(INSTRUMENT_LIFETIME.total_seconds())
    digits = charge.order_id[-_MAX_REFERENCE_DIGITS:]
    reference = digits if charge.order_id.isdigit() else "0"
    if wanted.method == METHOD_QR:
        qr = pey.create_qr(
            amount=amount,
            concept=charge.concept,
            expiration_seconds=seconds,
            reference=reference,
            metadata=metadata,
        )
        return {"qr_id": qr.id, "qr_string": qr.qr_string}
    if wanted.method == METHOD_PUSH:
        push = pey.create_push(
            amount=amount,
            phone_number=wanted.phone or "",
            concept=charge.concept,
            expiration_seconds=seconds,
            reference=reference,
            metadata=metadata,
        )
        return {"transaction_id": push.transaction_id}
    link = pey.create_payment_link(
        amount=amount,
        success_url=wanted.success_url or "",
        back_url=wanted.back_url or "",
        client_reference_id=charge.charge_id,
        metadata=metadata,
    )
    return {"link_id": link.id, "link_url": link.url}


# Checked in this order: the first group an error belongs to names its failure.
_FAILURES: tuple[tuple[tuple[type[PeyError], ...], str], ...] = (
    ((PeyValidationError, PeyConfigurationError), FAILURE_NOT_SENT),
    ((PeyServerError, PeyProtocolError), FAILURE_OUTCOME_UNKNOWN),
    ((PeyAuthError, PeyForbiddenError), FAILURE_KEY_REJECTED),
    ((PeyRateLimitError,), FAILURE_RATE_LIMITED),
    ((PeyApiError,), FAILURE_REJECTED),
)


def _failure(error: PeyError) -> str:
    """Name what went wrong. When in doubt the outcome is unknown, the careful answer."""
    if isinstance(error, PeyTransportError):
        return FAILURE_OUTCOME_UNKNOWN if error.request_sent else FAILURE_UNREACHABLE
    return next(
        (failure for classes, failure in _FAILURES if isinstance(error, classes)),
        FAILURE_OUTCOME_UNKNOWN,
    )


def _pey_api_key(store_id: str) -> Secret:
    try:
        return credential_vault().get(store_id, CredentialKind.PEY_API_KEY)
    except (CredentialNotFoundError, CredentialUnreadableError):
        pass
    # Raised out here so that the vault's error is not chained to the answer.
    logger.error("the store's pey api key cannot be read", store_id=store_id)
    raise ApiError(
        HTTPStatus.CONFLICT,
        "store_must_reconnect",
        "The store's Pey credentials cannot be used. Connect the store again.",
    )


# --- The charge --------------------------------------------------------------


def _owned(book: ChargeBook, store_id: str, charge_id: str) -> Charge:
    charge = book.get(charge_id)
    # Another store's charge is answered exactly like one that does not exist.
    if charge is None or charge.store_id != store_id:
        raise ApiError(HTTPStatus.NOT_FOUND, "charge_not_found", "There is no such charge.")
    return charge


def _settled(book: ChargeBook, charge: Charge, now: datetime) -> Charge:
    """The charge, after writing off an instrument whose invocation died mid-way."""
    stale = charge.abandoned(now) if charge.is_open else None
    if stale is None:
        return charge
    logger.warning(
        "instrument abandoned while being created",
        charge_id=charge.charge_id,
        store_id=charge.store_id,
        method=stale.method,
    )
    try:
        return book.save(charge, charge.not_created(stale.number, FAILURE_ABANDONED))
    except ChargeChangedError:
        # Somebody else settled it, or closed the charge. Their version is the truth.
        return book.get(charge.charge_id) or charge


def _instrument_to_go_back_to(charge: Charge, wanted: _Wanted, now: datetime) -> Instrument | None:
    """An instrument the buyer already has for this method, so that Pey need not be asked.

    Refuses a second push while an earlier one may still be on a phone: two requests that
    can both be accepted are two payments.
    """
    if wanted.method != METHOD_PUSH:
        return charge.reusable(wanted.method, now)
    waiting = charge.push_that_may_reach_a_phone(now)
    if waiting is None:
        return None
    if waiting.state == STATE_ACTIVE and waiting.phone_last4 == wanted.phone_last4:
        return waiting
    gone_at = (
        waiting.expires_at
        if waiting.state == STATE_ACTIVE and waiting.expires_at is not None
        else waiting.started_at + CREATION_TIMEOUT + INSTRUMENT_LIFETIME
    )
    raise ApiError(
        HTTPStatus.CONFLICT,
        "push_pending",
        "A payment request is already waiting on a phone. Use another method, or try again "
        "when it has expired.",
        headers={"Retry-After": str(max(1, ceil((gone_at - now).total_seconds())))},
    )


def _view(charge: Charge, now: datetime) -> dict[str, Any]:
    """The charge as the store sees it. What can be paid with is shown only while it can."""
    view: dict[str, Any] = {
        "charge_id": charge.charge_id,
        "order_id": charge.order_id,
        "order_key_hash": charge.order_key_hash,
        "status": charge.status,
        "amount": str(from_centavos(charge.amount_centavos)),
        "expires_at": charge.expires_at.isoformat(timespec="seconds"),
        "method": None,
    }
    current = charge.current_instrument
    if current is not None:
        view["method"] = current.method
        until = current.expires_at
        if charge.status == STATUS_PENDING and until is not None and current.is_live(now):
            # After a switch the charge lives as long as its last instrument, so the one on
            # screen can run out first. This is the time a countdown should show.
            view["payable_until"] = until.isoformat(timespec="seconds")
            if current.method == METHOD_QR:
                view["qr_string"] = current.qr_string
            elif current.method == METHOD_LINK:
                view["payment_link_url"] = current.link_url
            else:
                view["push_sent"] = True
                view["phone_last4"] = current.phone_last4
    latest = charge.latest
    if charge.is_open and latest.state == STATE_FAILED:
        view["failure"] = {"method": latest.method, "code": latest.failure}
    if charge.closed_at is not None:
        view["closed_at"] = charge.closed_at.isoformat(timespec="seconds")
    if charge.closing_transaction_id is not None:
        # The Pey transaction that paid the charge, or whose amount did not match.
        view["transaction_id"] = charge.closing_transaction_id
    return view


def _now() -> datetime:
    return datetime.now(UTC)


def _in_progress() -> ApiError:
    return ApiError(
        HTTPStatus.CONFLICT,
        "charge_in_progress",
        "Another request is setting up this charge. Ask again in a moment.",
        headers={"Retry-After": str(IN_PROGRESS_RETRY_SECONDS)},
    )


# --- The request -------------------------------------------------------------


def _matching(fields: dict[str, Any], name: str, pattern: re.Pattern[str]) -> str:
    value = fields.get(name)
    if isinstance(value, str) and pattern.fullmatch(value):
        return value
    raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_request", f"'{name}' is not valid.")


def _amount(fields: dict[str, Any]) -> int:
    """The amount in centavos. It arrives as text with two decimals, never as a float."""
    text = fields.get("amount")
    centavos = 0
    if isinstance(text, str) and _AMOUNT.fullmatch(text):
        centavos = int(text.replace(".", ""))
    if not 0 < centavos <= to_centavos(MAX_PUSH_AMOUNT):
        raise ApiError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "'amount' must be text with two decimals, such as \"150.00\", above zero and at "
            "most 1000000.00.",
        )
    return centavos


def _concept(fields: dict[str, Any]) -> str:
    text = fields.get("concept")
    concept: str | None = None
    if isinstance(text, str) and len(text) <= MAX_CONCEPT_INPUT:
        try:
            concept = normalize_concept(text)
        except PeyValidationError:
            concept = None
    if concept is None:
        raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_request", "'concept' is not valid.")
    return concept


def _wanted(fields: dict[str, Any], store_id: str) -> _Wanted:
    method = fields.get("method")
    if method not in METHODS:
        raise ApiError(
            HTTPStatus.BAD_REQUEST, "invalid_request", "'method' must be qr, push or link."
        )
    given = {name for name in ("phone", "success_url", "back_url") if name in fields}
    needed = {METHOD_PUSH: {"phone"}, METHOD_LINK: {"success_url", "back_url"}}.get(method, set())
    if given != needed:
        raise ApiError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "Send 'phone' with push, 'success_url' and 'back_url' with link, and none of them "
            "otherwise.",
        )
    if method == METHOD_PUSH:
        return _Wanted(method=method, phone=_matching(fields, "phone", _PHONE))
    if method == METHOD_LINK:
        site = _site_of(store_id)
        return _Wanted(
            method=method,
            success_url=_return_url(fields, "success_url", site),
            back_url=_return_url(fields, "back_url", site),
        )
    return _Wanted(method=method)


def _site_of(store_id: str) -> str:
    store = store_directory().get_store(store_id)
    if store is None:
        raise ApiError(HTTPStatus.FORBIDDEN, "forbidden", "The store is not active.")
    return store.site_url


def _return_url(fields: dict[str, Any], name: str, site_url: str) -> str:
    """Where Pey sends the buyer back to. It must be a page of the store itself, on https."""
    value = fields.get(name)
    parts = None
    same_site = False
    if isinstance(value, str) and 0 < len(value) <= MAX_URL_LENGTH and value.isascii():
        try:
            parts = urlsplit(value)
            site = urlsplit(site_url)
            same_site = (parts.hostname, parts.port) == (site.hostname, site.port)
        except ValueError:
            parts = None
    if (
        parts is None
        or parts.scheme != "https"
        or not same_site
        or parts.username is not None
        or parts.password is not None
        or any(character.isspace() for character in str(value))
    ):
        raise ApiError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            f"'{name}' must be an https address of the store.",
        )
    return str(value)


def _refuse(error: ApiError) -> Response[str]:
    return error_response(error)


def _changed(_: ChargeChangedError) -> Response[str]:
    return error_response(
        ApiError(
            HTTPStatus.CONFLICT,
            "charge_changed",
            "The charge changed while this request was being handled. Read it again.",
        )
    )


app.exception_handler(ApiError)(_refuse)
app.exception_handler(ChargeChangedError)(_changed)


@logger.inject_lambda_context(correlation_id_path=correlation_paths.API_GATEWAY_HTTP)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    return guarded(
        lambda: app.resolve(event, context), safe=(CredentialError, PeyError, StoreError)
    )
