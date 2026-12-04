"""Connecting a store, and what a connected store can do to its own record.

- ``POST /v1/stores/connect`` (public): redeems an onboarding code. The body carries the
  code, the store's Pey API key and Pey webhook secret, and the store's URL. This is the
  only request that is not signed, because the store has no secret yet: the code is its
  credential, and it works once. The answer carries the store's two secrets, once.
- ``GET /v1/stores/{store_id}`` (signed): the store's record. The plugin uses it to test
  its connection.
- ``POST /v1/stores/{store_id}/rotate-secret`` (signed): replaces ``store_secret`` and
  ``notify_secret`` and returns the new ones.
- ``PUT /v1/stores/{store_id}/pey-credentials`` (signed): replaces the Pey API key, the Pey
  webhook secret, or both, after the merchant changed them in Pey's portal.

Nothing here logs a body or a header, and no error names a value from the request.
"""

import os
from http import HTTPStatus
from typing import Any
from urllib.parse import urlsplit

from aws_lambda_powertools import Logger
from aws_lambda_powertools.event_handler import APIGatewayHttpResolver, Response
from aws_lambda_powertools.logging import correlation_paths
from aws_lambda_powertools.utilities.typing import LambdaContext

from cobro_inmediato.api import ApiError, error_response, guarded, json_object, json_response
from cobro_inmediato.credentials import CredentialError, CredentialKind, credential_vault
from cobro_inmediato.secret import Secret
from cobro_inmediato.store_auth import (
    BodyMismatchError,
    is_signing_secret,
    new_secret,
    raw_body,
    signed_body,
)
from cobro_inmediato.stores import (
    InvalidOnboardingCodeError,
    Store,
    StoreError,
    UnknownStoreError,
    store_directory,
)
from pey_client import (
    PeyAuthError,
    PeyError,
    PeyForbiddenError,
    PeyRateLimitError,
    create_pey_client,
)

logger = Logger()
app = APIGatewayHttpResolver()

MAX_BODY_BYTES = 8 * 1024
MAX_API_KEY_LENGTH = 512
MAX_CODE_LENGTH = 200
MAX_URL_LENGTH = 2048
# Lets a store on plain http connect. For the local stack only: see ``_http_allowed``.
ALLOW_HTTP_VARIABLE = "ALLOW_HTTP_STORE_URLS"


# --- Routes ------------------------------------------------------------------


@app.post("/v1/stores/connect")
def connect() -> Response[str]:
    fields = json_object(
        raw_body(app.current_event.raw_event),
        max_bytes=MAX_BODY_BYTES,
        required=("onboarding_code", "pey_api_key", "pey_webhook_secret", "site_url"),
    )
    code = _text(fields, "onboarding_code", MAX_CODE_LENGTH)
    api_key, webhook_secret = _api_key(fields), _webhook_secret(fields)
    site_url = _site_url(fields["site_url"])

    directory = store_directory()
    try:
        ticket = directory.check_onboarding_code(code)
    except InvalidOnboardingCodeError:
        return _invalid_code()
    _check_with_pey(api_key)

    vault = credential_vault()
    store_secret, notify_secret = new_secret(), new_secret()
    sealed = [
        vault.seal(ticket.store_id, kind, secret)
        for kind, secret in (
            (CredentialKind.PEY_API_KEY, api_key),
            (CredentialKind.PEY_WEBHOOK_SECRET, webhook_secret),
            (CredentialKind.STORE_SECRET, store_secret),
            (CredentialKind.NOTIFY_SECRET, notify_secret),
        )
    ]
    try:
        directory.connect(ticket, site_url=site_url, credentials=sealed)
    except InvalidOnboardingCodeError:
        # Lost a race with another request for the same code, or the code was replaced.
        return _invalid_code()

    logger.info("store connected", store_id=ticket.store_id, reconnect=ticket.reconnect)
    event = app.current_event
    # API Gateway only speaks https. The local adapter says so when it is plain http.
    local_http = _http_allowed() and event.headers.get("x-forwarded-proto") == "http"
    scheme, domain = "http" if local_http else "https", event.request_context.domain_name
    return json_response(
        HTTPStatus.CREATED,
        {
            "store_id": ticket.store_id,
            "store_secret": store_secret.reveal(),
            "notify_secret": notify_secret.reveal(),
            "pey_webhook_url": f"{scheme}://{domain}/v1/pey/webhooks/{ticket.store_id}",
        },
    )


@app.get("/v1/stores/<store_id>")
def show(store_id: str) -> Response[str]:
    store, _ = _signed_by(store_id)
    return json_response(
        HTTPStatus.OK,
        {
            "store_id": store.store_id,
            "status": store.status,
            "site_url": store.site_url,
            "connected_at": store.connected_at,
        },
    )


@app.post("/v1/stores/<store_id>/rotate-secret")
def rotate_secret(store_id: str) -> Response[str]:
    store, body = _signed_by(store_id)
    if body:
        json_object(body, max_bytes=MAX_BODY_BYTES)

    vault = credential_vault()
    store_secret, notify_secret = new_secret(), new_secret()
    _replace(
        store,
        [
            vault.seal(store.store_id, CredentialKind.STORE_SECRET, store_secret),
            vault.seal(store.store_id, CredentialKind.NOTIFY_SECRET, notify_secret),
        ],
    )
    logger.info("store secrets rotated", store_id=store.store_id)
    return json_response(
        HTTPStatus.OK,
        {"store_secret": store_secret.reveal(), "notify_secret": notify_secret.reveal()},
    )


@app.put("/v1/stores/<store_id>/pey-credentials")
def replace_pey_credentials(store_id: str) -> Response[str]:
    store, body = _signed_by(store_id)
    fields = json_object(
        body, max_bytes=MAX_BODY_BYTES, optional=("pey_api_key", "pey_webhook_secret")
    )
    api_key = _api_key(fields) if "pey_api_key" in fields else None
    webhook_secret = _webhook_secret(fields) if "pey_webhook_secret" in fields else None
    if api_key is None and webhook_secret is None:
        raise ApiError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "Send 'pey_api_key', 'pey_webhook_secret' or both.",
        )

    vault = credential_vault()
    sealed = []
    if api_key is not None:
        _check_with_pey(api_key)
        sealed.append(vault.seal(store.store_id, CredentialKind.PEY_API_KEY, api_key))
    if webhook_secret is not None:
        sealed.append(vault.seal(store.store_id, CredentialKind.PEY_WEBHOOK_SECRET, webhook_secret))
    _replace(store, sealed)
    logger.info(
        "pey credentials replaced",
        store_id=store.store_id,
        api_key=api_key is not None,
        webhook_secret=webhook_secret is not None,
    )
    return Response(status_code=HTTPStatus.NO_CONTENT.value, headers={"Cache-Control": "no-store"})


# --- Helpers -----------------------------------------------------------------


def _signed_by(store_id: str) -> tuple[Store, bytes]:
    """The store that signed this request and its body, if it is the store in the path."""
    signer: str | None = None
    body = b""
    try:
        signer, body = signed_body(app.current_event.raw_event)
    except BodyMismatchError:
        signer = None
    if signer is None:
        raise ApiError(
            HTTPStatus.UNAUTHORIZED, "body_not_signed", "The body does not match its signature."
        )
    if signer != store_id:
        raise ApiError(HTTPStatus.FORBIDDEN, "forbidden", "A store can only act on itself.")
    store = store_directory().get_store(signer)
    if store is None or not store.is_active:
        raise ApiError(HTTPStatus.FORBIDDEN, "forbidden", "The store is not active.")
    return store, body


def _replace(store: Store, sealed: list[dict[str, Any]]) -> None:
    replaced = True
    try:
        store_directory().replace_credentials(store.store_id, sealed)
    except UnknownStoreError:
        replaced = False
    if not replaced:
        raise ApiError(HTTPStatus.FORBIDDEN, "forbidden", "The store is not active.")


def _invalid_code() -> Response[str]:
    # One answer for a malformed, unknown, expired or used code.
    return error_response(
        ApiError(
            HTTPStatus.FORBIDDEN,
            "invalid_onboarding_code",
            "The onboarding code is not valid. Ask the operator for a new one.",
        )
    )


def _text(fields: dict[str, Any], name: str, max_length: int) -> Secret:
    """A non-empty printable string field, wrapped at once: every such field is a secret."""
    value = fields.get(name)
    if (
        isinstance(value, str)
        and 0 < len(value) <= max_length
        and value.isascii()
        and value.isprintable()
        and " " not in value
    ):
        return Secret(value)
    raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_request", f"'{name}' is not valid.")


def _api_key(fields: dict[str, Any]) -> Secret:
    # TODO(pey-docs): the format of an API key is not documented, so only its shape as a
    # header value is checked here. Pey itself says whether it is a key.
    return _text(fields, "pey_api_key", MAX_API_KEY_LENGTH)


def _webhook_secret(fields: dict[str, Any]) -> Secret:
    if not is_signing_secret(fields.get("pey_webhook_secret")):
        raise ApiError(
            HTTPStatus.BAD_REQUEST,
            "invalid_request",
            "'pey_webhook_secret' must be the secret Pey shows for the webhook: whsec_...",
        )
    return Secret(fields["pey_webhook_secret"])


def _http_allowed() -> bool:
    """Whether a store may be on plain http. Never in AWS: notifications carry order data."""
    if os.environ.get(ALLOW_HTTP_VARIABLE, "").strip().lower() not in ("1", "true"):
        return False
    if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        raise StoreError(f"{ALLOW_HTTP_VARIABLE} is for local development and cannot be set in AWS")
    return True


def _site_url(value: object) -> str:
    """The store's base URL, normalized. Where notifications will be sent."""
    problem = "'site_url' must be the https address of the store."
    if not isinstance(value, str) or not 0 < len(value) <= MAX_URL_LENGTH or not value.isascii():
        raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_request", problem)
    parts = None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        parts = None
    schemes = ("https", "http") if _http_allowed() else ("https",)
    if (
        parts is None
        or parts.scheme not in schemes
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or any(character.isspace() for character in value)
    ):
        raise ApiError(HTTPStatus.BAD_REQUEST, "invalid_request", problem)
    host = parts.hostname if port is None else f"{parts.hostname}:{port}"
    return f"{parts.scheme}://{host}{parts.path.rstrip('/')}"


def _check_with_pey(api_key: Secret) -> None:
    """Ask Pey whether it accepts the key. Raises the ``ApiError`` to answer with if not."""
    failure: ApiError
    try:
        with create_pey_client(api_key.reveal()) as pey:
            pey.validate_api_key()
    except (PeyAuthError, PeyForbiddenError) as error:
        logger.info("pey rejected the api key", pey_error=str(error))
        failure = ApiError(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            "pey_key_rejected",
            "Pey did not accept the API key. Check it in the Pey portal.",
        )
    except PeyRateLimitError as error:
        logger.warning("pey is rate limiting", pey_error=str(error))
        failure = ApiError(
            HTTPStatus.SERVICE_UNAVAILABLE,
            "pey_unavailable",
            "Pey is not answering right now. Try again in a minute.",
            headers={"Retry-After": "60"},
        )
    except PeyError as error:
        logger.warning("pey could not check the api key", pey_error=str(error))
        failure = ApiError(
            HTTPStatus.BAD_GATEWAY,
            "pey_unavailable",
            "Pey is not answering right now. Try again in a minute.",
        )
    else:
        return
    raise failure


def _refuse(error: ApiError) -> Response[str]:
    return error_response(error)


app.exception_handler(ApiError)(_refuse)


@logger.inject_lambda_context(correlation_id_path=correlation_paths.API_GATEWAY_HTTP)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    return guarded(
        lambda: app.resolve(event, context), safe=(CredentialError, PeyError, StoreError)
    )
