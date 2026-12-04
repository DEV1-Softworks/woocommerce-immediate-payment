"""PEY_MODE picks the client, and a mistake can never fake a payment in production."""

import pytest

from pey_client import (
    FakePeyClient,
    PeyClient,
    PeyConfigurationError,
    create_pey_client,
    pey_mode,
)
from pey_client.fake import default_fake_api
from tests.pey_client.support import API_KEY


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PEY_MODE", raising=False)
    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)


def test_the_default_is_the_real_client() -> None:
    with create_pey_client(API_KEY) as client:
        assert type(client) is PeyClient
    assert pey_mode() == "live"


@pytest.mark.parametrize("value", ["live", "LIVE", " live ", ""])
def test_live_mode(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PEY_MODE", value)

    with create_pey_client(API_KEY) as client:
        assert type(client) is PeyClient


@pytest.mark.parametrize("value", ["fake", "FAKE", " Fake "])
def test_fake_mode_shares_one_fake_pey_across_clients(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PEY_MODE", value)

    with create_pey_client(API_KEY) as first, create_pey_client(API_KEY) as second:
        assert isinstance(first, FakePeyClient)
        assert isinstance(second, FakePeyClient)
        assert first.api is second.api is default_fake_api()


@pytest.mark.parametrize("value", ["test", "sandbox", "true", "0", "fake2", "liv"])
def test_an_unknown_mode_is_an_error_not_a_guess(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PEY_MODE", value)

    with pytest.raises(PeyConfigurationError, match="PEY_MODE must be 'live' or 'fake'"):
        create_pey_client(API_KEY)


def test_the_fake_refuses_to_run_in_lambda(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PEY_MODE", "fake")
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "cobro-inmediato-charges")

    with pytest.raises(PeyConfigurationError, match="cannot run in AWS Lambda"):
        create_pey_client(API_KEY)


def test_live_mode_runs_in_lambda(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "cobro-inmediato-charges")

    with create_pey_client(API_KEY) as client:
        assert type(client) is PeyClient
