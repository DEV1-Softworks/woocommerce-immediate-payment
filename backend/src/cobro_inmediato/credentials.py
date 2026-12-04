"""Each store's credentials, encrypted with KMS and kept in DynamoDB.

A store hands us its Pey API key and Pey webhook secret once, when it connects. From then
on the plaintext exists in exactly one place: the memory of the Lambda invocation that is
about to use it. At rest there is only a KMS ciphertext in the store's DynamoDB items.

How a credential is protected:

- **KMS does the encryption.** The plaintext is sent to ``kms:Encrypt`` and comes back from
  ``kms:Decrypt``; no key material and no cryptography live in this code. The KMS key
  policy names the functions that may call either (``infra/stacks/credentials_key.py``),
  so reading the table is not enough to read a credential.
- **Each ciphertext is bound to its store and its purpose** through the KMS encryption
  context. A ciphertext copied into another store's item, or into the slot of another
  kind of credential, does not decrypt. The context is also what the key policy matches
  on, so a function allowed to decrypt webhook secrets cannot decrypt API keys.
- **Nothing is cached.** Every ``get`` is a fresh ``kms:Decrypt``, which also leaves one
  CloudTrail record per use, with the store and the purpose in it.
- **Nothing is logged.** This module writes no log lines, its errors carry no secret, and
  it silences the botocore loggers that would print the request and response bodies.
"""

import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from functools import cache
from typing import TYPE_CHECKING, Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from cobro_inmediato.secret import Secret

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_kms import KMSClient

TABLE_NAME_VARIABLE = "TABLE_NAME"
KEY_ID_VARIABLE = "CREDENTIALS_KEY_ID"

# The most kms:Encrypt accepts. A credential anywhere near this size is not a credential.
MAX_SECRET_BYTES = 4096

_STORE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# kms:Decrypt answers these when the ciphertext, its context or its key is not the expected
# one. Everything else (throttling, access denied, an outage) says nothing about the item.
_UNREADABLE_CODES = frozenset({"InvalidCiphertextException", "IncorrectKeyException"})


class CredentialKind(StrEnum):
    """What a stored credential is for. The value is the ``purpose`` in the KMS context.

    ``deployment.json`` lists the same values, for the CDK app to build key policies from.
    """

    PEY_API_KEY = "pey_api_key"
    PEY_WEBHOOK_SECRET = "pey_webhook_secret"  # noqa: S105 - a label, not a secret
    # Signs the store's requests to the backend.
    STORE_SECRET = "store_secret"  # noqa: S105
    # Signs the backend's notifications to the store.
    NOTIFY_SECRET = "notify_secret"  # noqa: S105


class CredentialError(Exception):
    """Base class for the errors of the credential vault. None carries a secret."""


class CredentialConfigurationError(CredentialError):
    """The vault cannot be built or was called with an argument it cannot accept."""


class CredentialNotFoundError(CredentialError):
    """The store has no credential of this kind."""

    def __init__(self, store_id: str, kind: CredentialKind) -> None:
        self.store_id = store_id
        self.kind = kind
        super().__init__(f"store {store_id} has no {kind.value}")


class CredentialUnreadableError(CredentialError):
    """A stored credential does not decrypt for this store and purpose.

    The item was tampered with, copied from elsewhere, or encrypted under a key that has
    since been replaced. The store has to connect again.
    """

    def __init__(self, operation: str, code: str, request_id: str | None = None) -> None:
        self.operation = operation
        self.code = code
        self.request_id = request_id
        super().__init__(f"{operation}: {code} (requestId={request_id or 'unknown'})")


class CredentialServiceError(CredentialError):
    """KMS or DynamoDB failed or refused the call. ``code`` is the AWS error code."""

    def __init__(self, operation: str, code: str, request_id: str | None = None) -> None:
        self.operation = operation
        self.code = code
        self.request_id = request_id
        super().__init__(f"{operation}: {code} (requestId={request_id or 'unknown'})")


class CredentialVault:
    """Stores, reads and deletes one store's credentials."""

    def __init__(
        self,
        *,
        table_name: str,
        key_id: str,
        dynamodb: "DynamoDBClient",
        kms: "KMSClient",
    ) -> None:
        self._table_name = table_name
        self._key_id = key_id
        self._dynamodb = dynamodb
        self._kms = kms

    def put(self, store_id: str, kind: CredentialKind, secret: Secret) -> None:
        """Encrypt the secret and store it, replacing any previous one of the same kind."""
        item = self.seal(store_id, kind, secret)
        _aws(
            "dynamodb:PutItem",
            lambda: self._dynamodb.put_item(TableName=self._table_name, Item=item),
        )

    def seal(self, store_id: str, kind: CredentialKind, secret: Secret) -> dict[str, Any]:
        """Encrypt the secret and return the item that stores it, without writing it.

        For a caller that has to write several credentials, or a credential and something
        else, in one DynamoDB transaction. The item holds the ciphertext only.
        """
        key = _item_key(store_id, kind)
        if not isinstance(secret, Secret):
            raise CredentialConfigurationError("the credential must be wrapped in Secret")
        # The plaintext is never bound to a name here: an error raised below carries this
        # frame in its traceback, and error trackers print the local variables of a frame.
        if len(secret.reveal().encode()) > MAX_SECRET_BYTES:
            raise CredentialConfigurationError(
                f"the credential is longer than {MAX_SECRET_BYTES} bytes"
            )

        encrypted = _aws(
            "kms:Encrypt",
            lambda: self._kms.encrypt(
                KeyId=self._key_id,
                Plaintext=secret.reveal().encode(),
                EncryptionContext=_context(store_id, kind),
            ),
        )
        return {
            **key,
            "ciphertext": {"B": encrypted["CiphertextBlob"]},
            # The key KMS actually used: tells a rotated-out key from a foreign one.
            "key_arn": {"S": encrypted["KeyId"]},
            "updated_at": {"S": datetime.now(UTC).isoformat(timespec="seconds")},
        }

    def get(self, store_id: str, kind: CredentialKind) -> Secret:
        """Decrypt and return the store's credential. Use it and let it go: never keep it."""
        key = _item_key(store_id, kind)
        found = _aws(
            "dynamodb:GetItem",
            lambda: self._dynamodb.get_item(
                TableName=self._table_name, Key=key, ConsistentRead=True
            ),
        )
        if "Item" not in found:
            raise CredentialNotFoundError(store_id, kind)
        ciphertext = found["Item"].get("ciphertext", {}).get("B")
        if not isinstance(ciphertext, bytes) or not ciphertext:
            raise CredentialUnreadableError("dynamodb:GetItem", "MalformedItem")

        # As in put(): the decrypted bytes go straight into a Secret, never into a local.
        secret = _as_secret(
            _aws(
                "kms:Decrypt",
                lambda: self._kms.decrypt(
                    # Naming the key makes KMS refuse a ciphertext made under any other one.
                    KeyId=self._key_id,
                    CiphertextBlob=ciphertext,
                    EncryptionContext=_context(store_id, kind),
                ),
            )["Plaintext"]
        )
        if secret is None:
            raise CredentialUnreadableError("kms:Decrypt", "MalformedPlaintext")
        return secret

    def delete(self, store_id: str, kind: CredentialKind) -> None:
        """Remove the store's credential of this kind. Deleting a missing one is not an error."""
        key = _item_key(store_id, kind)
        _aws(
            "dynamodb:DeleteItem",
            lambda: self._dynamodb.delete_item(TableName=self._table_name, Key=key),
        )


@cache
def credential_vault() -> CredentialVault:
    """The vault of this deployment, built once per process from ``TABLE_NAME`` and
    ``CREDENTIALS_KEY_ID``. What is reused is the AWS clients, never a credential.

    Only a function that the KMS key policy names can use it; the others get
    ``CredentialServiceError`` with code ``AccessDeniedException``.
    """
    table_name = os.environ.get(TABLE_NAME_VARIABLE)
    key_id = os.environ.get(KEY_ID_VARIABLE)
    if not table_name or not key_id:
        raise CredentialConfigurationError(
            f"{TABLE_NAME_VARIABLE} and {KEY_ID_VARIABLE} must be set to use store credentials"
        )
    # Fail fast: these calls sit in the path of a buyer waiting for a QR.
    config = Config(
        connect_timeout=2, read_timeout=5, retries={"mode": "standard", "max_attempts": 3}
    )
    return CredentialVault(
        table_name=table_name,
        key_id=key_id,
        dynamodb=boto3.client("dynamodb", config=config),
        kms=boto3.client("kms", config=config),
    )


def _context(store_id: str, kind: CredentialKind) -> dict[str, str]:
    """The KMS encryption context. Decryption needs exactly the same pairs."""
    return {"store_id": store_id, "purpose": kind.value}


def _item_key(store_id: object, kind: object) -> dict[str, Any]:
    if not isinstance(store_id, str) or not _STORE_ID.fullmatch(store_id):
        raise CredentialConfigurationError("store_id is not a valid store identifier")
    if not isinstance(kind, CredentialKind):
        raise CredentialConfigurationError("kind must be a CredentialKind")
    return {"pk": {"S": f"STORE#{store_id}"}, "sk": {"S": f"CREDENTIAL#{kind.value}"}}


def _as_secret(plaintext: bytes) -> Secret | None:
    """The decrypted bytes as a secret, or ``None`` if this vault cannot have stored them.

    The caller raises: an error raised from inside this ``except`` block would be chained
    to a ``UnicodeDecodeError`` that carries the plaintext.
    """
    try:
        return Secret(plaintext.decode())
    except ValueError:
        return None


def _aws[T](operation: str, call: Callable[[], T]) -> T:
    """Run one AWS call and turn its failure into one of our errors.

    The error is raised after the ``except`` block has ended, so the botocore exception is
    not chained to it: its traceback holds the request, and the request holds the secret.
    """
    failure: CredentialError
    try:
        return call()
    except ClientError as error:
        code = str(error.response.get("Error", {}).get("Code") or "Unknown")
        request_id = error.response.get("ResponseMetadata", {}).get("RequestId")
        kind = CredentialUnreadableError if code in _UNREADABLE_CODES else CredentialServiceError
        failure = kind(operation, code, request_id if isinstance(request_id, str) else None)
    except BotoCoreError as error:
        failure = CredentialServiceError(operation, type(error).__name__)
    raise failure


class _NoWireLogs(logging.Filter):
    """Drops the DEBUG records in which botocore prints request and response bodies.

    The body of ``kms:Encrypt`` and the answer of ``kms:Decrypt`` are the plaintext in
    base64. A filter, unlike a level, still holds when someone turns every logger up to
    DEBUG to chase an unrelated problem.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno > logging.DEBUG


_WIRE_LOGGERS = ("botocore.endpoint", "botocore.parsers")
_NO_WIRE_LOGS = _NoWireLogs()
for _name in _WIRE_LOGGERS:
    logging.getLogger(_name).addFilter(_NO_WIRE_LOGS)
