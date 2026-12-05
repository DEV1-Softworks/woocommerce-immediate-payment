"""Local table creation must produce the key schema described in the deployment."""

from collections.abc import Iterator
from typing import TYPE_CHECKING

import boto3
import pytest
from moto import mock_aws

from cobro_inmediato.deployment import load_deployment
from local_adapter.table import ensure_table

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

TABLE_NAME = "cobro-inmediato-test"


@pytest.fixture
def dynamodb() -> Iterator["DynamoDBClient"]:
    with mock_aws():
        yield boto3.client("dynamodb")


def test_table_is_created_with_the_described_keys(dynamodb: "DynamoDBClient") -> None:
    created = ensure_table(dynamodb, TABLE_NAME, load_deployment().table)

    table = dynamodb.describe_table(TableName=TABLE_NAME)["Table"]
    index = table["GlobalSecondaryIndexes"][0]
    ttl = dynamodb.describe_time_to_live(TableName=TABLE_NAME)["TimeToLiveDescription"]

    assert created is True
    assert table["KeySchema"] == [
        {"AttributeName": "pk", "KeyType": "HASH"},
        {"AttributeName": "sk", "KeyType": "RANGE"},
    ]
    assert table["BillingModeSummary"]["BillingMode"] == "PAY_PER_REQUEST"
    assert index["IndexName"] == "gsi1"
    assert index["KeySchema"] == [
        {"AttributeName": "gsi1pk", "KeyType": "HASH"},
        {"AttributeName": "gsi1sk", "KeyType": "RANGE"},
    ]
    assert index["Projection"]["ProjectionType"] == "KEYS_ONLY"
    assert ttl["AttributeName"] == "ttl"
    assert ttl["TimeToLiveStatus"] == "ENABLED"


def test_existing_table_is_left_alone(dynamodb: "DynamoDBClient") -> None:
    table = load_deployment().table
    ensure_table(dynamodb, TABLE_NAME, table)
    dynamodb.put_item(TableName=TABLE_NAME, Item={"pk": {"S": "STORE#1"}, "sk": {"S": "STORE#1"}})

    created = ensure_table(dynamodb, TABLE_NAME, table)

    assert created is False
    assert dynamodb.scan(TableName=TABLE_NAME)["Count"] == 1
