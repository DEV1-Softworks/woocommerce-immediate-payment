"""Onboarding codes, store records and nonces."""

import hashlib
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from cobro_inmediato.credentials import CredentialKind
from cobro_inmediato.secret import Secret
from cobro_inmediato.stores import (
    InvalidOnboardingCodeError,
    StoreError,
    UnknownStoreError,
    store_directory,
)
from tests.support import SITE_URL, Backend

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
CODE = re.compile(r"(st_[0-9a-f]{24})\.([A-Za-z0-9_-]{43})")


def sealed(backend: Backend, store_id: str, value: str = "a-credential") -> list[dict[str, Any]]:
    return [backend.vault.seal(store_id, CredentialKind.PEY_API_KEY, Secret(value))]


# --- Issuing ----------------------------------------------------------------------


def test_a_code_names_its_store_and_only_its_hash_is_stored(backend: Backend) -> None:
    issued = backend.directory.issue_onboarding_code(now=NOW)

    match = CODE.fullmatch(issued.code.reveal())
    assert match is not None
    assert match.group(1) == issued.store_id
    assert issued.reconnect is False
    assert issued.expires_at == NOW + timedelta(hours=72)
    [item] = backend.items(f"ONBOARDING#{issued.store_id}")
    assert item["code_hash"]["S"] == hashlib.sha256(match.group(2).encode()).hexdigest()
    assert item["ttl"]["N"] == item["expires_at"]["N"] == str(int(issued.expires_at.timestamp()))
    assert match.group(2) not in backend.everything_stored()
    # Issuing a code does not create the store.
    assert backend.directory.get_store(issued.store_id) is None


def test_codes_never_repeat(backend: Backend) -> None:
    codes = {backend.directory.issue_onboarding_code().code.reveal() for _ in range(20)}

    assert len(codes) == 20
    assert len({code.split(".")[0] for code in codes}) == 20


@pytest.mark.parametrize("valid_for", [timedelta(0), timedelta(hours=-1), timedelta(hours=73)])
def test_a_code_lives_72_hours_at_most(backend: Backend, valid_for: timedelta) -> None:
    with pytest.raises(ValueError, match="72 hours"):
        backend.directory.issue_onboarding_code(valid_for=valid_for)


def test_a_reconnect_code_needs_an_existing_store(backend: Backend) -> None:
    with pytest.raises(UnknownStoreError):
        backend.directory.issue_onboarding_code(store_id="st_000000000000000000000000")
    with pytest.raises(UnknownStoreError):
        backend.directory.issue_onboarding_code(store_id="not-a-store-id")


# --- Checking ---------------------------------------------------------------------


def test_a_fresh_code_checks_out_as_often_as_needed(backend: Backend) -> None:
    issued = backend.directory.issue_onboarding_code(now=NOW)

    first = backend.directory.check_onboarding_code(issued.code, now=NOW)
    second = backend.directory.check_onboarding_code(issued.code, now=NOW + timedelta(hours=71))

    assert first == second
    assert first.store_id == issued.store_id
    assert first.reconnect is False


def test_an_expired_code_is_refused_even_before_the_ttl_removes_it(backend: Backend) -> None:
    issued = backend.directory.issue_onboarding_code(now=NOW, valid_for=timedelta(hours=1))

    with pytest.raises(InvalidOnboardingCodeError):
        backend.directory.check_onboarding_code(issued.code, now=NOW + timedelta(hours=1))
    assert backend.items(f"ONBOARDING#{issued.store_id}")


def test_wrong_unknown_and_malformed_codes_are_refused_alike(backend: Backend) -> None:
    issued = backend.directory.issue_onboarding_code()
    store_id, secret = issued.code.reveal().split(".")
    wrong_secret = ("A" if secret[0] != "A" else "B") + secret[1:]
    candidates = [
        f"{store_id}.{wrong_secret}",
        f"st_{'0' * 24}.{secret}",
        store_id,
        secret,
        f"{store_id}.{secret}.",
        f"{store_id}.{secret[:-1]}",
        f"{store_id.upper()}.{secret}",
        "x",
    ]

    for candidate in candidates:
        with pytest.raises(InvalidOnboardingCodeError) as error:
            backend.directory.check_onboarding_code(Secret(candidate))
        # Nothing tells the cases apart, and nothing echoes the code.
        assert str(error.value) == ""


def test_a_new_code_replaces_the_previous_one(backend: Backend) -> None:
    store = backend.connected_store()
    first = backend.directory.issue_onboarding_code(store_id=store.store_id)
    second = backend.directory.issue_onboarding_code(store_id=store.store_id)

    with pytest.raises(InvalidOnboardingCodeError):
        backend.directory.check_onboarding_code(first.code)
    assert backend.directory.check_onboarding_code(second.code).reconnect is True


# --- Connecting -------------------------------------------------------------------


def test_connecting_creates_the_store_and_consumes_the_code(backend: Backend) -> None:
    issued = backend.directory.issue_onboarding_code(now=NOW)
    ticket = backend.directory.check_onboarding_code(issued.code, now=NOW)

    backend.directory.connect(
        ticket, site_url=SITE_URL, credentials=sealed(backend, issued.store_id), now=NOW
    )

    store = backend.directory.get_store(issued.store_id)
    assert store is not None
    assert (store.status, store.site_url, store.is_active) == ("active", SITE_URL, True)
    assert store.connected_at == "2026-12-04T12:00:00+00:00"
    assert backend.items(f"ONBOARDING#{issued.store_id}") == []
    assert backend.vault.get(issued.store_id, CredentialKind.PEY_API_KEY).reveal() == "a-credential"
    with pytest.raises(InvalidOnboardingCodeError):
        backend.directory.check_onboarding_code(issued.code, now=NOW)


def test_a_ticket_is_redeemed_once(backend: Backend) -> None:
    """Two requests that both checked the code before either connected: one wins."""
    issued = backend.directory.issue_onboarding_code()
    first = backend.directory.check_onboarding_code(issued.code)
    second = backend.directory.check_onboarding_code(issued.code)

    backend.directory.connect(
        first, site_url=SITE_URL, credentials=sealed(backend, issued.store_id, "the-winner")
    )
    with pytest.raises(InvalidOnboardingCodeError):
        backend.directory.connect(
            second,
            site_url="https://attacker.example",
            credentials=sealed(backend, issued.store_id, "the-loser"),
        )

    # The loser changed nothing: not the store, not its credentials.
    store = backend.directory.get_store(issued.store_id)
    assert store is not None
    assert store.site_url == SITE_URL
    assert backend.vault.get(issued.store_id, CredentialKind.PEY_API_KEY).reveal() == "the-winner"


def test_a_code_that_expires_between_check_and_connect_is_refused(backend: Backend) -> None:
    issued = backend.directory.issue_onboarding_code(now=NOW, valid_for=timedelta(hours=1))
    ticket = backend.directory.check_onboarding_code(issued.code, now=NOW)

    with pytest.raises(InvalidOnboardingCodeError):
        backend.directory.connect(
            ticket,
            site_url=SITE_URL,
            credentials=sealed(backend, issued.store_id),
            now=NOW + timedelta(hours=2),
        )

    assert backend.directory.get_store(issued.store_id) is None
    assert backend.items(f"STORE#{issued.store_id}") == []


def test_reconnecting_replaces_credentials_and_keeps_the_store(backend: Backend) -> None:
    store = backend.connected_store()
    issued = backend.directory.issue_onboarding_code(store_id=store.store_id)
    ticket = backend.directory.check_onboarding_code(issued.code)

    backend.directory.connect(
        ticket,
        site_url="https://nueva.example",
        credentials=sealed(backend, store.store_id, "a-new-key"),
    )

    again = backend.directory.get_store(store.store_id)
    assert again is not None
    assert again.site_url == "https://nueva.example"
    assert backend.vault.get(store.store_id, CredentialKind.PEY_API_KEY).reveal() == "a-new-key"


def test_a_code_for_a_new_store_cannot_overwrite_an_existing_one(backend: Backend) -> None:
    store = backend.connected_store()
    issued = backend.directory.issue_onboarding_code(store_id=store.store_id)
    ticket = backend.directory.check_onboarding_code(issued.code)
    as_new = type(ticket)(store_id=ticket.store_id, code_hash=ticket.code_hash, reconnect=False)

    with pytest.raises(InvalidOnboardingCodeError):
        backend.directory.connect(
            as_new, site_url="https://attacker.example", credentials=sealed(backend, store.store_id)
        )

    unchanged = backend.directory.get_store(store.store_id)
    assert unchanged is not None
    assert unchanged.site_url == SITE_URL


def test_credentials_of_another_store_are_refused(backend: Backend) -> None:
    issued = backend.directory.issue_onboarding_code()
    ticket = backend.directory.check_onboarding_code(issued.code)

    with pytest.raises(ValueError, match="not a sealed credential of this store"):
        backend.directory.connect(
            ticket,
            site_url=SITE_URL,
            credentials=sealed(backend, "st_ffffffffffffffffffffffff"),
        )
    with pytest.raises(ValueError, match="not a sealed credential of this store"):
        backend.directory.connect(
            ticket,
            site_url=SITE_URL,
            credentials=[{"pk": {"S": f"STORE#{issued.store_id}"}, "sk": {"S": "STORE"}}],
        )


# --- Replacing credentials --------------------------------------------------------


def test_credentials_are_replaced_for_an_active_store_only(backend: Backend) -> None:
    store = backend.connected_store()
    backend.directory.replace_credentials(store.store_id, sealed(backend, store.store_id, "new"))
    assert backend.vault.get(store.store_id, CredentialKind.PEY_API_KEY).reveal() == "new"

    backend.dynamodb.update_item(
        TableName="cobro-inmediato-test",
        Key={"pk": {"S": f"STORE#{store.store_id}"}, "sk": {"S": "STORE"}},
        UpdateExpression="SET #status = :suspended",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":suspended": {"S": "suspended"}},
    )
    with pytest.raises(UnknownStoreError):
        backend.directory.replace_credentials(
            store.store_id, sealed(backend, store.store_id, "newer")
        )
    unknown = "st_000000000000000000000000"
    with pytest.raises(UnknownStoreError):
        backend.directory.replace_credentials(unknown, sealed(backend, unknown))

    assert backend.vault.get(store.store_id, CredentialKind.PEY_API_KEY).reveal() == "new"
    assert backend.items(f"STORE#{unknown}") == []


# --- Nonces -----------------------------------------------------------------------


def test_a_request_id_is_accepted_once_per_store(backend: Backend) -> None:
    store, other = "st_aaaaaaaaaaaaaaaaaaaaaaaa", "st_bbbbbbbbbbbbbbbbbbbbbbbb"

    assert backend.directory.use_nonce(store, "msg_0123456789abcdef", now=NOW) is True
    assert backend.directory.use_nonce(store, "msg_0123456789abcdef", now=NOW) is False
    assert backend.directory.use_nonce(store, "msg_another_request_id", now=NOW) is True
    assert backend.directory.use_nonce(other, "msg_0123456789abcdef", now=NOW) is True

    [item] = backend.items(f"NONCE#{store}#msg_0123456789abcdef")
    assert item["ttl"]["N"] == str(int((NOW + timedelta(minutes=10)).timestamp()))


# --- Configuration ----------------------------------------------------------------


def test_the_directory_needs_a_table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TABLE_NAME", raising=False)

    with pytest.raises(StoreError, match="TABLE_NAME"):
        store_directory()
