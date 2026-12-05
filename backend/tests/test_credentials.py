"""Store credentials: encrypted by KMS, bound to their store and purpose, never visible.

KMS and DynamoDB are moto's in-process fakes. moto's KMS authenticates the encryption
context the way the real service does, so the binding tests here mean something; the same
properties are checked against the local emulator by ``make smoke``.
"""

import base64
import logging
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from moto import mock_aws

import cobro_inmediato.credentials as credentials_module
from cobro_inmediato.credentials import (
    MAX_SECRET_BYTES,
    CredentialConfigurationError,
    CredentialError,
    CredentialKind,
    CredentialNotFoundError,
    CredentialServiceError,
    CredentialUnreadableError,
    CredentialVault,
    credential_vault,
)
from cobro_inmediato.deployment import load_deployment
from cobro_inmediato.secret import Secret
from local_adapter.table import ensure_table

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_kms import KMSClient

TABLE_NAME = "cobro-inmediato-test"
# Made up. The tests look for these two values in logs, errors and the table.
API_KEY = "pey-api-key-THAT-MUST-STAY-SECRET-0123456789"  # gitleaks:allow
WEBHOOK_SECRET = "whsec_VGhpcyBpcyBub3QgYSByZWFsIHNlY3JldA=="  # gitleaks:allow
STORE = "store-a"
OTHER_STORE = "store-b"
BROKEN_STORE = "store_broken"


def every_form_of(secret: str) -> tuple[str, ...]:
    """The secret as text and as the base64 botocore puts on the wire."""
    encoded = base64.b64encode(secret.encode()).decode()
    return (secret, encoded, encoded.rstrip("="))


@pytest.fixture
def aws() -> Iterator[None]:
    with mock_aws():
        yield


@pytest.fixture
def dynamodb(aws: None) -> "DynamoDBClient":
    client = boto3.client("dynamodb")
    ensure_table(client, TABLE_NAME, load_deployment().table)
    return client


@pytest.fixture
def kms(aws: None) -> "KMSClient":
    return boto3.client("kms")


@pytest.fixture
def key_id(kms: "KMSClient") -> str:
    return kms.create_key(Description="test credentials key")["KeyMetadata"]["Arn"]


@pytest.fixture
def vault(dynamodb: "DynamoDBClient", kms: "KMSClient", key_id: str) -> CredentialVault:
    return CredentialVault(table_name=TABLE_NAME, key_id=key_id, dynamodb=dynamodb, kms=kms)


def stored_item(dynamodb: "DynamoDBClient", store_id: str, kind: CredentialKind) -> dict[str, Any]:
    found = dynamodb.get_item(
        TableName=TABLE_NAME,
        Key={"pk": {"S": f"STORE#{store_id}"}, "sk": {"S": f"CREDENTIAL#{kind.value}"}},
    )
    return dict(found["Item"])


# --- Storing and reading ---------------------------------------------------------


def test_a_credential_comes_back_as_it_went_in(vault: CredentialVault) -> None:
    vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))
    vault.put(STORE, CredentialKind.PEY_WEBHOOK_SECRET, Secret(WEBHOOK_SECRET))

    api_key = vault.get(STORE, CredentialKind.PEY_API_KEY)
    webhook_secret = vault.get(STORE, CredentialKind.PEY_WEBHOOK_SECRET)

    assert isinstance(api_key, Secret)
    assert api_key.reveal() == API_KEY
    assert webhook_secret.reveal() == WEBHOOK_SECRET


def test_the_table_holds_only_ciphertext(
    vault: CredentialVault, dynamodb: "DynamoDBClient", key_id: str
) -> None:
    vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))

    item = stored_item(dynamodb, STORE, CredentialKind.PEY_API_KEY)
    assert set(item) == {"pk", "sk", "ciphertext", "key_arn", "updated_at"}
    assert item["key_arn"]["S"] == key_id
    assert item["updated_at"]["S"].endswith("+00:00")
    everything = repr(dynamodb.scan(TableName=TABLE_NAME)["Items"])
    for form in every_form_of(API_KEY):
        assert form not in everything
    assert API_KEY.encode() not in item["ciphertext"]["B"]


@pytest.mark.parametrize("kind", list(CredentialKind))
def test_every_kind_of_credential_is_kept_apart(
    vault: CredentialVault, kind: CredentialKind
) -> None:
    for each in CredentialKind:
        vault.put(STORE, each, Secret(f"the value of {each.value}"))

    assert vault.get(STORE, kind).reveal() == f"the value of {kind.value}"


def test_sealing_encrypts_and_writes_nothing(
    vault: CredentialVault, dynamodb: "DynamoDBClient", key_id: str
) -> None:
    """For callers that write several credentials in one transaction of their own."""
    item = vault.seal(STORE, CredentialKind.STORE_SECRET, Secret(API_KEY))

    assert dynamodb.scan(TableName=TABLE_NAME)["Items"] == []
    assert set(item) == {"pk", "sk", "ciphertext", "key_arn", "updated_at"}
    assert (item["pk"]["S"], item["sk"]["S"]) == (f"STORE#{STORE}", "CREDENTIAL#store_secret")
    assert item["key_arn"]["S"] == key_id
    for form in every_form_of(API_KEY):
        assert form not in repr(item)

    # Written as it is, by whoever asked for it, it reads back like any credential.
    dynamodb.put_item(TableName=TABLE_NAME, Item=item)
    assert vault.get(STORE, CredentialKind.STORE_SECRET).reveal() == API_KEY


def test_each_store_has_its_own_credentials(vault: CredentialVault) -> None:
    vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))
    vault.put(OTHER_STORE, CredentialKind.PEY_API_KEY, Secret("the-other-store-key"))

    assert vault.get(STORE, CredentialKind.PEY_API_KEY).reveal() == API_KEY
    assert vault.get(OTHER_STORE, CredentialKind.PEY_API_KEY).reveal() == "the-other-store-key"


def test_putting_again_replaces_the_credential(vault: CredentialVault) -> None:
    vault.put(STORE, CredentialKind.PEY_WEBHOOK_SECRET, Secret(WEBHOOK_SECRET))
    vault.put(STORE, CredentialKind.PEY_WEBHOOK_SECRET, Secret("whsec_rotated"))

    assert vault.get(STORE, CredentialKind.PEY_WEBHOOK_SECRET).reveal() == "whsec_rotated"


def test_a_missing_credential_is_not_found(vault: CredentialVault) -> None:
    vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))

    with pytest.raises(CredentialNotFoundError) as error:
        vault.get(STORE, CredentialKind.PEY_WEBHOOK_SECRET)
    with pytest.raises(CredentialNotFoundError):
        vault.get(OTHER_STORE, CredentialKind.PEY_API_KEY)

    assert str(error.value) == "store store-a has no pey_webhook_secret"
    assert (error.value.store_id, error.value.kind) == (
        STORE,
        CredentialKind.PEY_WEBHOOK_SECRET,
    )


def test_a_deleted_credential_is_gone_and_deleting_twice_is_fine(
    vault: CredentialVault, dynamodb: "DynamoDBClient"
) -> None:
    vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))
    vault.put(STORE, CredentialKind.PEY_WEBHOOK_SECRET, Secret(WEBHOOK_SECRET))

    vault.delete(STORE, CredentialKind.PEY_API_KEY)
    vault.delete(STORE, CredentialKind.PEY_API_KEY)

    with pytest.raises(CredentialNotFoundError):
        vault.get(STORE, CredentialKind.PEY_API_KEY)
    assert vault.get(STORE, CredentialKind.PEY_WEBHOOK_SECRET).reveal() == WEBHOOK_SECRET
    assert dynamodb.scan(TableName=TABLE_NAME)["Count"] == 1


def test_nothing_is_cached_between_reads(vault: CredentialVault, kms: "KMSClient") -> None:
    vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))
    calls: list[str] = []
    kms.meta.events.register("before-call.kms.Decrypt", lambda **_: calls.append("Decrypt"))

    first = vault.get(STORE, CredentialKind.PEY_API_KEY)
    second = vault.get(STORE, CredentialKind.PEY_API_KEY)

    assert calls == ["Decrypt", "Decrypt"]
    assert first is not second
    assert API_KEY not in repr(vars(vault))


def test_unicode_and_the_largest_secret_survive(vault: CredentialVault) -> None:
    accented = "clave-ñandú-✓"
    largest = "k" * MAX_SECRET_BYTES

    vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(accented))
    vault.put(OTHER_STORE, CredentialKind.PEY_API_KEY, Secret(largest))

    assert vault.get(STORE, CredentialKind.PEY_API_KEY).reveal() == accented
    assert vault.get(OTHER_STORE, CredentialKind.PEY_API_KEY).reveal() == largest


# --- What KMS is told --------------------------------------------------------------


def test_kms_is_given_the_store_and_purpose_as_encryption_context(
    vault: CredentialVault, kms: "KMSClient", key_id: str
) -> None:
    seen: list[tuple[str, dict[str, Any]]] = []
    for operation in ("Encrypt", "Decrypt"):
        kms.meta.events.register(
            f"provide-client-params.kms.{operation}",
            lambda params, operation=operation, **_: seen.append((operation, dict(params))),
        )

    vault.put(STORE, CredentialKind.PEY_WEBHOOK_SECRET, Secret(WEBHOOK_SECRET))
    vault.get(STORE, CredentialKind.PEY_WEBHOOK_SECRET)

    context = {"store_id": STORE, "purpose": "pey_webhook_secret"}
    (encrypt, encrypted), (decrypt, decrypted) = seen
    assert (encrypt, decrypt) == ("Encrypt", "Decrypt")
    assert encrypted["EncryptionContext"] == decrypted["EncryptionContext"] == context
    # The key is named on decryption too, so a ciphertext made under another key is refused.
    assert encrypted["KeyId"] == decrypted["KeyId"] == key_id


def test_the_purposes_are_the_ones_the_deployment_description_lists() -> None:
    """The CDK app builds key policy conditions from that list: the two must not drift."""
    assert sorted(kind.value for kind in CredentialKind) == sorted(
        load_deployment().credential_purposes
    )


# --- A ciphertext only decrypts where it was put ------------------------------------


def move_item(
    dynamodb: "DynamoDBClient",
    source: tuple[str, CredentialKind],
    target: tuple[str, CredentialKind],
) -> None:
    item = stored_item(dynamodb, *source)
    item["pk"] = {"S": f"STORE#{target[0]}"}
    item["sk"] = {"S": f"CREDENTIAL#{target[1].value}"}
    dynamodb.put_item(TableName=TABLE_NAME, Item=item)


def test_a_ciphertext_copied_to_another_store_does_not_decrypt(
    vault: CredentialVault, dynamodb: "DynamoDBClient"
) -> None:
    vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))
    move_item(
        dynamodb, (STORE, CredentialKind.PEY_API_KEY), (OTHER_STORE, CredentialKind.PEY_API_KEY)
    )

    with pytest.raises(CredentialUnreadableError) as error:
        vault.get(OTHER_STORE, CredentialKind.PEY_API_KEY)

    assert error.value.code == "InvalidCiphertextException"
    assert error.value.operation == "kms:Decrypt"
    assert vault.get(STORE, CredentialKind.PEY_API_KEY).reveal() == API_KEY


def test_a_ciphertext_moved_to_another_purpose_does_not_decrypt(
    vault: CredentialVault, dynamodb: "DynamoDBClient"
) -> None:
    vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))
    move_item(
        dynamodb,
        (STORE, CredentialKind.PEY_API_KEY),
        (STORE, CredentialKind.PEY_WEBHOOK_SECRET),
    )

    with pytest.raises(CredentialUnreadableError):
        vault.get(STORE, CredentialKind.PEY_WEBHOOK_SECRET)


def test_a_tampered_ciphertext_does_not_decrypt(
    vault: CredentialVault, dynamodb: "DynamoDBClient"
) -> None:
    vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))
    item = stored_item(dynamodb, STORE, CredentialKind.PEY_API_KEY)
    ciphertext = bytearray(item["ciphertext"]["B"])
    ciphertext[-1] ^= 0x01
    item["ciphertext"] = {"B": bytes(ciphertext)}
    dynamodb.put_item(TableName=TABLE_NAME, Item=item)

    with pytest.raises(CredentialUnreadableError):
        vault.get(STORE, CredentialKind.PEY_API_KEY)


def test_a_ciphertext_made_under_another_key_does_not_decrypt(
    vault: CredentialVault, dynamodb: "DynamoDBClient", kms: "KMSClient"
) -> None:
    foreign_key = kms.create_key()["KeyMetadata"]["Arn"]
    foreign_vault = CredentialVault(
        table_name=TABLE_NAME, key_id=foreign_key, dynamodb=dynamodb, kms=kms
    )
    foreign_vault.put(STORE, CredentialKind.PEY_API_KEY, Secret("planted-by-an-attacker"))

    # KMS answers IncorrectKeyException (unreadable); moto answers AccessDeniedException.
    # Either way the planted value is not handed out.
    with pytest.raises(CredentialError) as error:
        vault.get(STORE, CredentialKind.PEY_API_KEY)

    assert error.value.code in {"IncorrectKeyException", "AccessDeniedException"}  # type: ignore[attr-defined]
    assert "planted" not in str(error.value)


@pytest.mark.parametrize(
    "item",
    [
        {"ciphertext": {"S": "not binary"}},
        {"ciphertext": {"B": b""}},
        {},
    ],
)
def test_an_item_without_a_usable_ciphertext_is_unreadable(
    vault: CredentialVault, dynamodb: "DynamoDBClient", item: dict[str, Any]
) -> None:
    key = {"pk": {"S": f"STORE#{STORE}"}, "sk": {"S": "CREDENTIAL#pey_api_key"}}
    if item.get("ciphertext") != {"B": b""}:
        dynamodb.put_item(TableName=TABLE_NAME, Item={**key, **item})
    else:
        # DynamoDB itself refuses an empty binary; the vault must still cope with the shape.
        dynamodb.put_item(TableName=TABLE_NAME, Item=key)

    with pytest.raises(CredentialUnreadableError) as error:
        vault.get(STORE, CredentialKind.PEY_API_KEY)

    assert error.value.code == "MalformedItem"


def test_a_plaintext_that_is_not_text_is_unreadable(
    vault: CredentialVault, dynamodb: "DynamoDBClient", kms: "KMSClient", key_id: str
) -> None:
    context = {"store_id": STORE, "purpose": "pey_api_key"}
    raw = b"\xff\xfe-binary-SECRET-bytes"
    blob = kms.encrypt(KeyId=key_id, Plaintext=raw, EncryptionContext=context)["CiphertextBlob"]
    dynamodb.put_item(
        TableName=TABLE_NAME,
        Item={
            "pk": {"S": f"STORE#{STORE}"},
            "sk": {"S": "CREDENTIAL#pey_api_key"},
            "ciphertext": {"B": blob},
        },
    )

    with pytest.raises(CredentialUnreadableError) as error:
        vault.get(STORE, CredentialKind.PEY_API_KEY)

    assert error.value.code == "MalformedPlaintext"
    # No UnicodeDecodeError rides along: it would carry the decrypted bytes.
    assert error.value.__cause__ is None
    assert error.value.__context__ is None


# --- Arguments ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "store_id",
    ["", "store a", "store/a", "store#a", "STORE#x", "ñ", "a" * 65, None, 5],
)
def test_a_store_id_that_could_reach_another_item_is_refused(
    vault: CredentialVault, dynamodb: "DynamoDBClient", store_id: Any
) -> None:
    for call in (
        lambda: vault.put(store_id, CredentialKind.PEY_API_KEY, Secret(API_KEY)),
        lambda: vault.get(store_id, CredentialKind.PEY_API_KEY),
        lambda: vault.delete(store_id, CredentialKind.PEY_API_KEY),
    ):
        with pytest.raises(CredentialConfigurationError, match="store_id"):
            call()

    assert dynamodb.scan(TableName=TABLE_NAME)["Count"] == 0


def test_the_kind_must_be_a_credential_kind(vault: CredentialVault) -> None:
    with pytest.raises(CredentialConfigurationError, match="CredentialKind"):
        vault.get(STORE, "pey_api_key")  # type: ignore[arg-type]


def test_a_bare_string_is_not_accepted_as_a_secret(
    vault: CredentialVault, dynamodb: "DynamoDBClient"
) -> None:
    with pytest.raises(CredentialConfigurationError, match="wrapped in Secret") as error:
        vault.put(STORE, CredentialKind.PEY_API_KEY, API_KEY)  # type: ignore[arg-type]

    assert API_KEY not in str(error.value)
    assert dynamodb.scan(TableName=TABLE_NAME)["Count"] == 0


def test_a_secret_too_long_for_kms_is_refused_before_any_call(
    vault: CredentialVault, dynamodb: "DynamoDBClient"
) -> None:
    with pytest.raises(CredentialConfigurationError, match="longer than 4096 bytes"):
        vault.put(STORE, CredentialKind.PEY_API_KEY, Secret("ñ" * (MAX_SECRET_BYTES // 2 + 1)))

    assert dynamodb.scan(TableName=TABLE_NAME)["Count"] == 0


# --- Failures of AWS -----------------------------------------------------------------


def refuse(kms: "KMSClient", operation: str, code: str) -> Callable[[], None]:
    """Make KMS answer an operation with an error. Returns a function that undoes it.

    moto does not model a disabled key or a key policy, so the refusal is injected where
    botocore would receive it.
    """

    def handler(**_: Any) -> None:
        response: Any = {
            "Error": {"Code": code, "Message": "refused"},
            "ResponseMetadata": {"RequestId": "req-refused"},
        }
        raise ClientError(response, operation)

    event = f"before-call.kms.{operation}"
    kms.meta.events.register(event, handler)
    return lambda: kms.meta.events.unregister(event, handler)


@pytest.mark.parametrize(
    "code",
    [
        "AccessDeniedException",
        "DisabledException",
        "KMSInvalidStateException",
        "KeyUnavailableException",
        "ThrottlingException",
        "KMSInternalException",
    ],
)
def test_a_refusal_by_kms_is_a_service_error_not_an_unreadable_item(
    vault: CredentialVault, kms: "KMSClient", code: str
) -> None:
    vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))
    refuse(kms, "Decrypt", code)
    refuse(kms, "Encrypt", code)

    with pytest.raises(CredentialServiceError) as get_error:
        vault.get(STORE, CredentialKind.PEY_API_KEY)
    with pytest.raises(CredentialServiceError) as put_error:
        vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))

    assert not isinstance(get_error.value, CredentialUnreadableError)
    assert (get_error.value.operation, get_error.value.code) == ("kms:Decrypt", code)
    assert (put_error.value.operation, put_error.value.code) == ("kms:Encrypt", code)
    assert str(get_error.value) == f"kms:Decrypt: {code} (requestId=req-refused)"


@pytest.mark.parametrize("code", ["InvalidCiphertextException", "IncorrectKeyException"])
def test_a_ciphertext_kms_cannot_read_is_unreadable(
    vault: CredentialVault, kms: "KMSClient", code: str
) -> None:
    vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))
    refuse(kms, "Decrypt", code)

    with pytest.raises(CredentialUnreadableError) as error:
        vault.get(STORE, CredentialKind.PEY_API_KEY)

    assert error.value.code == code


def test_a_missing_table_is_a_service_error(kms: "KMSClient", key_id: str) -> None:
    vault = CredentialVault(
        table_name="no-such-table", key_id=key_id, dynamodb=boto3.client("dynamodb"), kms=kms
    )

    with pytest.raises(CredentialServiceError) as error:
        vault.get(STORE, CredentialKind.PEY_API_KEY)

    assert (error.value.operation, error.value.code) == (
        "dynamodb:GetItem",
        "ResourceNotFoundException",
    )


def test_an_unreachable_service_is_a_service_error(
    vault: CredentialVault, kms: "KMSClient"
) -> None:
    def unreachable(**_: Any) -> None:
        raise EndpointConnectionError(endpoint_url="https://kms.us-east-1.amazonaws.com/")

    kms.meta.events.register("before-call.kms.Encrypt", unreachable)

    with pytest.raises(CredentialServiceError) as error:
        vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))

    assert (error.value.operation, error.value.code) == ("kms:Encrypt", "EndpointConnectionError")
    assert error.value.request_id is None


def test_nothing_is_stored_when_encryption_fails(
    vault: CredentialVault, dynamodb: "DynamoDBClient", kms: "KMSClient"
) -> None:
    refuse(kms, "Encrypt", "DisabledException")

    with pytest.raises(CredentialServiceError):
        vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))

    assert dynamodb.scan(TableName=TABLE_NAME)["Count"] == 0


# --- Building the vault from the environment ------------------------------------------


def test_the_vault_is_built_from_the_environment(
    dynamodb: "DynamoDBClient", key_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TABLE_NAME", TABLE_NAME)
    monkeypatch.setenv("CREDENTIALS_KEY_ID", key_id)

    vault = credential_vault()
    vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))

    assert vault.get(STORE, CredentialKind.PEY_API_KEY).reveal() == API_KEY


@pytest.mark.parametrize("missing", ["TABLE_NAME", "CREDENTIALS_KEY_ID"])
def test_the_vault_needs_both_settings(missing: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TABLE_NAME", TABLE_NAME)
    monkeypatch.setenv("CREDENTIALS_KEY_ID", "alias/some-key")
    monkeypatch.delenv(missing)

    with pytest.raises(CredentialConfigurationError, match="must be set"):
        credential_vault()


# --- Security rule 1: the credential never appears in logs or errors ----------------

SOURCE_FILE = Path(credentials_module.__file__)


def everything_logged(caplog: pytest.LogCaptureFixture) -> str:
    return caplog.text + "".join(repr(vars(record)) for record in caplog.records)


def everything_in(error: BaseException) -> str:
    """What a logger or an error tracker could show: text, attributes, traceback, and the
    local variables of this module's frames."""
    parts = [str(error), repr(error), repr(vars(error)), repr(error.args)]
    parts += traceback.format_exception(error)
    trace: TracebackType | None = error.__traceback__
    while trace is not None:
        if Path(trace.tb_frame.f_code.co_filename) == SOURCE_FILE:
            parts.append(repr(trace.tb_frame.f_locals))
        trace = trace.tb_next
    return "".join(parts)


def exercise(
    vault: CredentialVault, dynamodb: "DynamoDBClient", kms: "KMSClient", key_id: str
) -> list[CredentialError]:
    """Store and read both credentials, then walk through every failure."""
    raised: list[CredentialError] = []
    vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))
    vault.put(STORE, CredentialKind.PEY_WEBHOOK_SECRET, Secret(WEBHOOK_SECRET))
    vault.get(STORE, CredentialKind.PEY_API_KEY)
    vault.get(STORE, CredentialKind.PEY_WEBHOOK_SECRET)
    move_item(
        dynamodb, (STORE, CredentialKind.PEY_API_KEY), (OTHER_STORE, CredentialKind.PEY_API_KEY)
    )
    # A plaintext that holds a credential and is not text: the vault must refuse it
    # without showing it.
    context = {"store_id": BROKEN_STORE, "purpose": CredentialKind.PEY_API_KEY.value}
    dynamodb.put_item(
        TableName=TABLE_NAME,
        Item={
            "pk": {"S": f"STORE#{BROKEN_STORE}"},
            "sk": {"S": f"CREDENTIAL#{CredentialKind.PEY_API_KEY.value}"},
            "ciphertext": {
                "B": kms.encrypt(
                    KeyId=key_id, Plaintext=API_KEY.encode() + b"\xff", EncryptionContext=context
                )["CiphertextBlob"]
            },
        },
    )
    try:
        vault.get(BROKEN_STORE, CredentialKind.PEY_API_KEY)
    except CredentialError as error:
        raised.append(error)
    undo = [
        refuse(kms, "Decrypt", "DisabledException"),
        refuse(kms, "Encrypt", "DisabledException"),
    ]
    for call in (
        lambda: vault.get(OTHER_STORE, CredentialKind.PEY_WEBHOOK_SECRET),
        lambda: vault.get(STORE, CredentialKind.PEY_API_KEY),
        lambda: vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY)),
        lambda: vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY * 200)),
        lambda: vault.put("bad store", CredentialKind.PEY_API_KEY, Secret(API_KEY)),
    ):
        try:
            call()
        except CredentialError as error:
            raised.append(error)
    for restore in undo:
        restore()
    try:
        vault.get(OTHER_STORE, CredentialKind.PEY_API_KEY)
    except CredentialError as error:
        raised.append(error)
    return raised


def test_no_credential_reaches_a_log_or_an_error_with_every_logger_at_debug(
    vault: CredentialVault,
    dynamodb: "DynamoDBClient",
    kms: "KMSClient",
    key_id: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    raised = exercise(vault, dynamodb, kms, key_id)

    assert len(raised) == 7
    # botocore really was logging at DEBUG: signing and retry decisions are there.
    assert {"botocore.auth", "botocore.hooks"} <= {record.name for record in caplog.records}
    logged = everything_logged(caplog)
    for secret in (API_KEY, WEBHOOK_SECRET):
        for form in every_form_of(secret):
            assert form not in logged
    for error in raised:
        shown = everything_in(error)
        for secret in (API_KEY, WEBHOOK_SECRET):
            for form in every_form_of(secret):
                assert form not in shown
        # No botocore exception rides along: its traceback holds the request parameters.
        assert error.__cause__ is None
        assert error.__context__ is None


def test_without_the_filter_botocore_would_print_the_credential(
    vault: CredentialVault,
    dynamodb: "DynamoDBClient",
    kms: "KMSClient",
    key_id: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Proves the test above can fail: take the filter away and the plaintext is logged."""
    caplog.set_level(logging.DEBUG)
    wire_loggers = [logging.getLogger(name) for name in credentials_module._WIRE_LOGGERS]
    for wire_logger in wire_loggers:
        wire_logger.removeFilter(credentials_module._NO_WIRE_LOGS)
    try:
        exercise(vault, dynamodb, kms, key_id)
    finally:
        for wire_logger in wire_loggers:
            wire_logger.addFilter(credentials_module._NO_WIRE_LOGS)

    logged = everything_logged(caplog)
    assert base64.b64encode(API_KEY.encode()).decode() in logged


def test_the_wire_loggers_stay_quiet_even_when_their_level_is_forced_to_debug(
    vault: CredentialVault, caplog: pytest.LogCaptureFixture
) -> None:
    for name in credentials_module._WIRE_LOGGERS:
        caplog.set_level(logging.DEBUG, logger=name)

    vault.put(STORE, CredentialKind.PEY_API_KEY, Secret(API_KEY))
    vault.get(STORE, CredentialKind.PEY_API_KEY)

    assert not [r for r in caplog.records if r.name in credentials_module._WIRE_LOGGERS]
    for form in every_form_of(API_KEY):
        assert form not in everything_logged(caplog)


def test_the_filter_lets_warnings_from_the_wire_loggers_through(
    caplog: pytest.LogCaptureFixture,
) -> None:
    logging.getLogger("botocore.endpoint").warning("something an operator should see")

    assert "something an operator should see" in caplog.text
