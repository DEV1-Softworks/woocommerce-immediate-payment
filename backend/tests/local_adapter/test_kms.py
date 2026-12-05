"""The local key must exist once, under its alias, and work with the credential vault."""

from collections.abc import Iterator
from typing import TYPE_CHECKING

import boto3
import pytest
from moto import mock_aws

from cobro_inmediato.credentials import CredentialKind, CredentialVault
from cobro_inmediato.deployment import load_deployment
from cobro_inmediato.secret import Secret
from local_adapter.kms import ensure_key
from local_adapter.table import ensure_table

if TYPE_CHECKING:
    from mypy_boto3_kms import KMSClient

ALIAS = "alias/cobro-inmediato-test"


@pytest.fixture
def kms(monkeypatch: pytest.MonkeyPatch) -> Iterator["KMSClient"]:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        yield boto3.client("kms")


def test_key_is_created_under_the_alias(kms: "KMSClient") -> None:
    created = ensure_key(kms, ALIAS)

    key = kms.describe_key(KeyId=ALIAS)["KeyMetadata"]
    assert created is True
    assert key["KeyUsage"] == "ENCRYPT_DECRYPT"
    assert key["KeySpec"] == "SYMMETRIC_DEFAULT"
    assert key["Enabled"] is True


def test_existing_key_is_left_alone(kms: "KMSClient") -> None:
    ensure_key(kms, ALIAS)
    first = kms.describe_key(KeyId=ALIAS)["KeyMetadata"]["Arn"]

    created = ensure_key(kms, ALIAS)

    assert created is False
    assert kms.describe_key(KeyId=ALIAS)["KeyMetadata"]["Arn"] == first
    assert len(kms.list_keys()["Keys"]) == 1


@pytest.mark.parametrize(
    "alias", ["", "alias/", "cobro-inmediato", "arn:aws:kms:us-east-1:1:key/x"]
)
def test_anything_but_an_alias_is_refused(kms: "KMSClient", alias: str) -> None:
    with pytest.raises(ValueError, match="alias"):
        ensure_key(kms, alias)

    assert kms.list_keys()["Keys"] == []


def test_the_vault_works_with_the_alias_as_its_key_id(kms: "KMSClient") -> None:
    """Locally ``CREDENTIALS_KEY_ID`` is the alias; in AWS it is the key ARN."""
    dynamodb = boto3.client("dynamodb")
    ensure_table(dynamodb, "cobro-inmediato-test", load_deployment().table)
    ensure_key(kms, ALIAS)
    vault = CredentialVault(
        table_name="cobro-inmediato-test", key_id=ALIAS, dynamodb=dynamodb, kms=kms
    )

    vault.put("store_1", CredentialKind.PEY_API_KEY, Secret("a-key"))

    assert vault.get("store_1", CredentialKind.PEY_API_KEY).reveal() == "a-key"
