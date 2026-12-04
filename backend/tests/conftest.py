"""Shared fixtures."""

from collections.abc import Iterator
from datetime import UTC, datetime

import boto3
import pytest
from moto import mock_aws

from cobro_inmediato import queues
from cobro_inmediato.charges import charge_book
from cobro_inmediato.credentials import credential_vault
from cobro_inmediato.deliveries import deliveries
from cobro_inmediato.deployment import load_deployment
from cobro_inmediato.handlers import charges, confirmer, notifier, pey_webhooks, sweeper
from cobro_inmediato.stores import store_directory
from local_adapter.queues import QueueRunner, ensure_queues
from local_adapter.server import LocalApi
from local_adapter.table import ensure_table
from pey_client.fake import FakePeyApi, default_fake_api
from tests.support import TABLE_NAME, Backend, Clock, ConnectedStore


@pytest.fixture(autouse=True)
def _isolated_aws_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make sure no test can reach a real AWS account or a developer's local endpoints."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("AWS_ENDPOINT_URL_DYNAMODB", raising=False)
    monkeypatch.delenv("AWS_ENDPOINT_URL_KMS", raising=False)
    monkeypatch.delenv("AWS_ENDPOINT_URL_SQS", raising=False)
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "test")


@pytest.fixture(autouse=True)
def _fresh_clients() -> Iterator[None]:
    """The process-wide AWS clients belong to one test, and so does the fake Pey."""
    caches = (credential_vault, store_directory, charge_book, deliveries, queues.sqs)
    for cached in caches:
        cached.cache_clear()
    default_fake_api().reset()
    yield
    for cached in caches:
        cached.cache_clear()


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> Iterator[Backend]:
    """The whole backend on mocked AWS: its table, its key, a fake Pey and the local API."""
    with mock_aws():
        dynamodb = boto3.client("dynamodb")
        kms = boto3.client("kms")
        ensure_table(dynamodb, TABLE_NAME, load_deployment().table)
        key_id = kms.create_key(Description="test credentials key")["KeyMetadata"]["Arn"]
        monkeypatch.setenv("TABLE_NAME", TABLE_NAME)
        monkeypatch.setenv("CREDENTIALS_KEY_ID", key_id)
        monkeypatch.setenv("PEY_MODE", "fake")
        monkeypatch.delenv("ALLOW_HTTP_STORE_URLS", raising=False)
        sqs = boto3.client("sqs")
        queue_urls = ensure_queues(sqs, load_deployment(), "cobro-inmediato-test")
        for name, url in queue_urls.items():
            monkeypatch.setenv(f"QUEUE_URL_{name.upper()}", url)
        api = LocalApi(load_deployment())
        yield Backend(
            dynamodb=dynamodb,
            kms=kms,
            directory=store_directory(),
            vault=credential_vault(),
            api=api,
            sqs=sqs,
            queue_urls=queue_urls,
            runner=QueueRunner(load_deployment(), sqs, queue_urls, api.handler_for),
        )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """One clock for every handler, which the test moves."""
    clock = Clock(datetime.now(UTC).replace(microsecond=0))
    for handler in (charges, confirmer, notifier, pey_webhooks, sweeper):
        monkeypatch.setattr(handler, "_now", clock)
    return clock


@pytest.fixture
def store(backend: Backend) -> ConnectedStore:
    return backend.connected_store()


@pytest.fixture
def pey() -> FakePeyApi:
    return default_fake_api()
