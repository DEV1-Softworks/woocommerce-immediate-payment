"""The stores that use the backend: how one comes to exist and what is recorded about it.

Items of the single table, all keyed by the store id:

- ``STORE#<id>`` / ``STORE``: the store itself. Its credentials are the ``CREDENTIAL#...``
  items of the same partition, written by ``credentials.py``.
- ``ONBOARDING#<id>`` / ``ONBOARDING``: an onboarding code that has not been used yet. Only
  a hash of the code is kept. Expires through the table's TTL, 72 hours at most.
- ``NONCE#<id>#<message id>`` / ``NONCE``: the id of a signed request that was accepted,
  kept for ten minutes so the same request is not accepted twice.

**Onboarding.** The operator issues a code with ``scripts/issue_onboarding_code.py``. The
code is ``<store_id>.<secret>``: the store id is allocated here, before the store connects,
because the store's administrator needs it to build the webhook URL that Pey asks for
before it reveals the webhook secret (``docs/known-gaps.md``, gap 5). The code is good for
one connect. Connecting consumes the code, creates the store and writes its credentials in
a single DynamoDB transaction: a store is never half connected, and two requests racing
with the same code cannot both win.
"""

import hashlib
import hmac
import os
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import TYPE_CHECKING, Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from cobro_inmediato.credentials import TABLE_NAME_VARIABLE
from cobro_inmediato.secret import Secret
from cobro_inmediato.store_auth import STORE_ID, new_store_id

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

STATUS_ACTIVE = "active"
# Lets a store on plain http connect. For the local stack: see ``local_stores_allowed``.
ALLOW_HTTP_VARIABLE = "ALLOW_HTTP_STORE_URLS"

MAX_CODE_LIFETIME = timedelta(hours=72)
NONCE_LIFETIME = timedelta(minutes=10)

_CODE = re.compile(r"(st_[0-9a-f]{24})\.([A-Za-z0-9_-]{43})")


class StoreError(Exception):
    """Base class for the errors of this module. None carries a secret."""


class InvalidOnboardingCodeError(StoreError):
    """The code is malformed, unknown, expired or already used.

    One error for all four on purpose: the caller must not be able to tell them apart.
    """


class UnknownStoreError(StoreError):
    """No store has this id, or the store is not active."""


@dataclass(frozen=True, slots=True)
class Store:
    store_id: str
    status: str
    site_url: str
    connected_at: str

    @property
    def is_active(self) -> bool:
        return self.status == STATUS_ACTIVE


@dataclass(frozen=True, slots=True)
class IssuedCode:
    """A new onboarding code. This is the only moment the code itself exists on our side."""

    store_id: str
    code: Secret
    expires_at: datetime
    reconnect: bool


@dataclass(frozen=True, slots=True)
class OnboardingTicket:
    """A code that was checked and found valid. ``connect`` redeems it, once."""

    store_id: str
    code_hash: str
    reconnect: bool


class StoreDirectory:
    """Reads and writes store, onboarding and nonce items."""

    def __init__(self, *, table_name: str, dynamodb: "DynamoDBClient") -> None:
        self._table_name = table_name
        self._dynamodb = dynamodb

    # --- Onboarding codes ----------------------------------------------------

    def issue_onboarding_code(
        self,
        *,
        store_id: str | None = None,
        valid_for: timedelta = MAX_CODE_LIFETIME,
        now: datetime | None = None,
    ) -> IssuedCode:
        """Create an onboarding code and store its hash.

        Without ``store_id`` the code is for a new store. With it, the code lets an existing
        store connect again, which replaces its credentials and its secrets. A new code for
        a store replaces any unused code that store had.
        """
        if not timedelta(0) < valid_for <= MAX_CODE_LIFETIME:
            raise ValueError("an onboarding code is valid for at most 72 hours")
        now = now or datetime.now(UTC)
        reconnect = store_id is not None
        if store_id is None:
            store_id = new_store_id()
        elif self.get_store(store_id) is None:
            raise UnknownStoreError(f"store {store_id} does not exist")

        code = Secret(f"{store_id}.{secrets.token_urlsafe(32)}")
        expires_at = now + valid_for
        self._dynamodb.put_item(
            TableName=self._table_name,
            Item={
                **_onboarding_key(store_id),
                "code_hash": {"S": _parse(code)[1]},
                "reconnect": {"BOOL": reconnect},
                "created_at": {"S": _iso(now)},
                "expires_at": {"N": str(int(expires_at.timestamp()))},
                "ttl": {"N": str(int(expires_at.timestamp()))},
            },
        )
        return IssuedCode(
            store_id=store_id,
            code=code,
            expires_at=expires_at,
            reconnect=reconnect,
        )

    def check_onboarding_code(
        self, code: Secret, *, now: datetime | None = None
    ) -> OnboardingTicket:
        """Return a ticket for a valid code. Does not consume it: ``connect`` does."""
        now = now or datetime.now(UTC)
        store_id, code_hash = _parse(code)
        found = self._dynamodb.get_item(
            TableName=self._table_name, Key=_onboarding_key(store_id), ConsistentRead=True
        )
        item = found.get("Item")
        # The TTL deletes expired items late, so the expiry is checked here as well.
        if (
            item is None
            or not hmac.compare_digest(item.get("code_hash", {}).get("S", ""), code_hash)
            or int(item.get("expires_at", {}).get("N", "0")) <= now.timestamp()
        ):
            raise InvalidOnboardingCodeError
        return OnboardingTicket(
            store_id=store_id,
            code_hash=code_hash,
            reconnect=bool(item.get("reconnect", {}).get("BOOL", False)),
        )

    def connect(
        self,
        ticket: OnboardingTicket,
        *,
        site_url: str,
        credentials: Sequence[Mapping[str, Any]],
        now: datetime | None = None,
    ) -> None:
        """Redeem the code: create (or reconnect) the store and write its credentials.

        One transaction. It fails as a whole, with ``InvalidOnboardingCodeError``, if the
        code was used or replaced in the meantime, or if the store is not in the state the
        code was issued for. ``credentials`` are items sealed by ``CredentialVault.seal``.
        """
        now = now or datetime.now(UTC)
        self._transact(
            [
                {
                    "Delete": {
                        "TableName": self._table_name,
                        "Key": _onboarding_key(ticket.store_id),
                        "ConditionExpression": "code_hash = :hash AND expires_at > :now",
                        "ExpressionAttributeValues": {
                            ":hash": {"S": ticket.code_hash},
                            ":now": {"N": str(int(now.timestamp()))},
                        },
                    }
                },
                {
                    "Update": {
                        "TableName": self._table_name,
                        "Key": _store_key(ticket.store_id),
                        "UpdateExpression": (
                            "SET #status = :active, site_url = :site_url, connected_at = :at, "
                            "created_at = if_not_exists(created_at, :at)"
                        ),
                        "ConditionExpression": (
                            "attribute_exists(pk)"
                            if ticket.reconnect
                            else "attribute_not_exists(pk)"
                        ),
                        "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": {
                            ":active": {"S": STATUS_ACTIVE},
                            ":site_url": {"S": site_url},
                            ":at": {"S": _iso(now)},
                        },
                    }
                },
                *self._puts(ticket.store_id, credentials),
            ],
            on_condition_failure=InvalidOnboardingCodeError(),
        )

    # --- Stores --------------------------------------------------------------

    def get_store(self, store_id: str) -> Store | None:
        if not STORE_ID.fullmatch(store_id):
            return None
        found = self._dynamodb.get_item(
            TableName=self._table_name, Key=_store_key(store_id), ConsistentRead=True
        )
        item = found.get("Item")
        if item is None:
            return None
        return Store(
            store_id=store_id,
            status=item.get("status", {}).get("S", ""),
            site_url=item.get("site_url", {}).get("S", ""),
            connected_at=item.get("connected_at", {}).get("S", ""),
        )

    def replace_credentials(self, store_id: str, credentials: Sequence[Mapping[str, Any]]) -> None:
        """Write new credentials for an active store, all of them or none."""
        self._transact(
            [
                {
                    "ConditionCheck": {
                        "TableName": self._table_name,
                        "Key": _store_key(store_id),
                        "ConditionExpression": "#status = :active",
                        "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": {":active": {"S": STATUS_ACTIVE}},
                    }
                },
                *self._puts(store_id, credentials),
            ],
            on_condition_failure=UnknownStoreError(f"store {store_id} is not active"),
        )

    # --- Nonces --------------------------------------------------------------

    def use_nonce(self, store_id: str, message_id: str, *, now: datetime | None = None) -> bool:
        """Record the id of an accepted request. False if it was recorded before."""
        now = now or datetime.now(UTC)
        try:
            self._dynamodb.put_item(
                TableName=self._table_name,
                Item={
                    "pk": {"S": f"NONCE#{store_id}#{message_id}"},
                    "sk": {"S": "NONCE"},
                    "ttl": {"N": str(int((now + NONCE_LIFETIME).timestamp()))},
                },
                ConditionExpression="attribute_not_exists(pk)",
            )
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            return False
        return True

    # --- Internals -----------------------------------------------------------

    def _puts(
        self, store_id: str, credentials: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        partition = _store_key(store_id)["pk"]
        for item in credentials:
            # A sealed credential of another store has no business in this transaction.
            if item.get("pk") != partition or "ciphertext" not in item:
                raise ValueError("not a sealed credential of this store")
        return [
            {"Put": {"TableName": self._table_name, "Item": dict(item)}} for item in credentials
        ]

    def _transact(self, items: list[dict[str, Any]], *, on_condition_failure: StoreError) -> None:
        try:
            self._dynamodb.transact_write_items(TransactItems=items)  # type: ignore[arg-type]
        except ClientError as error:
            reasons: Any = error.response.get("CancellationReasons") or []
            if error.response.get("Error", {}).get(
                "Code"
            ) != "TransactionCanceledException" or not any(
                reason.get("Code") == "ConditionalCheckFailed" for reason in reasons
            ):
                raise
        else:
            return
        raise on_condition_failure


def local_stores_allowed() -> bool:
    """Whether a store may be on plain http and on a private address: the local stack only.

    Never in AWS: a store's URL is where notifications about its orders are sent.
    """
    if os.environ.get(ALLOW_HTTP_VARIABLE, "").strip().lower() not in ("1", "true"):
        return False
    if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        raise StoreError(f"{ALLOW_HTTP_VARIABLE} is for local development and cannot be set in AWS")
    return True


@cache
def store_directory() -> StoreDirectory:
    """The directory of this deployment, built once per process from ``TABLE_NAME``."""
    table_name = os.environ.get(TABLE_NAME_VARIABLE)
    if not table_name:
        raise StoreError(f"{TABLE_NAME_VARIABLE} must be set")
    config = Config(
        connect_timeout=2, read_timeout=5, retries={"mode": "standard", "max_attempts": 3}
    )
    return StoreDirectory(table_name=table_name, dynamodb=boto3.client("dynamodb", config=config))


def _store_key(store_id: str) -> dict[str, Any]:
    return {"pk": {"S": f"STORE#{store_id}"}, "sk": {"S": "STORE"}}


def _onboarding_key(store_id: str) -> dict[str, Any]:
    return {"pk": {"S": f"ONBOARDING#{store_id}"}, "sk": {"S": "ONBOARDING"}}


def _parse(code: Secret) -> tuple[str, str]:
    """Split a code into its store id and the hash of its secret part.

    The secret part is 256 random bits, so a plain hash is enough: there is nothing to guess.
    """
    match = _CODE.fullmatch(code.reveal())
    if match is None:
        raise InvalidOnboardingCodeError
    return match.group(1), hashlib.sha256(match.group(2).encode()).hexdigest()


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")
