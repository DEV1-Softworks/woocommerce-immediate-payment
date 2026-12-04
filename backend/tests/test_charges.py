"""The charge and its instruments, and the conditional writes that keep them single."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from cobro_inmediato.charges import (
    CREATION_TIMEOUT,
    FAILURE_ABANDONED,
    FAILURE_OUTCOME_UNKNOWN,
    INSTRUMENT_LIFETIME,
    METHOD_LINK,
    METHOD_PUSH,
    METHOD_QR,
    OPEN_INDEX_PARTITION,
    REUSE_MARGIN,
    STATE_ACTIVE,
    STATE_CREATING,
    STATE_FAILED,
    STATUS_FAILED,
    STATUS_PAID,
    STATUS_PENDING,
    SWITCH_WINDOW,
    Charge,
    ChargeBook,
    ChargeChangedError,
)
from tests.support import TABLE_NAME, Backend

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
STORE = "st_0123456789abcdef01234567"
KEY_HASH = "ab" * 32


def started(*, order_id: str = "1001", method: str = METHOD_QR, store_id: str = STORE) -> Charge:
    return Charge.start(
        store_id=store_id,
        order_id=order_id,
        order_key_hash=KEY_HASH,
        amount_centavos=15_000,
        concept="Pedido 1001",
        method=method,
        phone_last4="4567" if method == METHOD_PUSH else None,
        now=NOW,
    )


def with_qr(charge: Charge, number: int = 1, *, expires_at: datetime | None = None) -> Charge:
    return charge.created(
        number,
        expires_at=expires_at or NOW + INSTRUMENT_LIFETIME,
        qr_id=f"qr-{number}",
        qr_string=f"qr-string-{number}",
    )


@pytest.fixture
def book(backend: Backend) -> ChargeBook:
    return ChargeBook(table_name=TABLE_NAME, dynamodb=backend.dynamodb)


# --- A new charge -------------------------------------------------------------------


def test_a_new_charge_is_pending_with_one_instrument_being_created() -> None:
    charge = started()

    assert charge.charge_id.startswith("ch_")
    assert len(charge.charge_id) == 35
    assert (charge.status, charge.current, charge.version) == (STATUS_PENDING, 0, 1)
    assert charge.expires_at == NOW + INSTRUMENT_LIFETIME
    [instrument] = charge.instruments
    assert (instrument.number, instrument.method, instrument.state) == (1, "qr", STATE_CREATING)
    assert charge.being_created(NOW) == instrument
    assert charge.current_instrument is None


def test_charge_ids_never_repeat() -> None:
    assert len({started().charge_id for _ in range(50)}) == 50


# --- One order, one charge ----------------------------------------------------------


def test_an_order_takes_one_charge_and_the_loser_changes_nothing(
    backend: Backend, book: ChargeBook
) -> None:
    first, second = started(), started()

    assert book.open(first) is True
    assert book.open(second) is False

    assert book.for_order(STORE, "1001") == first
    assert book.get(second.charge_id) is None
    assert len(backend.items(f"ORDER#{STORE}#1001")) == 1


def test_orders_of_different_stores_do_not_collide(book: ChargeBook) -> None:
    mine = started()
    theirs = started(store_id="st_ffffffffffffffffffffffff")

    assert book.open(mine) is True
    assert book.open(theirs) is True
    assert book.for_order(STORE, "1001") == mine
    assert book.for_order("st_ffffffffffffffffffffffff", "1001") == theirs


def test_an_order_without_a_charge_has_none(book: ChargeBook) -> None:
    assert book.for_order(STORE, "404") is None
    assert book.get("ch_" + "0" * 32) is None
    assert book.get("../../STORE") is None


def test_a_charge_reads_back_exactly_as_it_was_written(book: ChargeBook) -> None:
    charge = started(method=METHOD_PUSH)
    book.open(charge)
    charge = book.save(
        charge, charge.created(1, expires_at=NOW + INSTRUMENT_LIFETIME, transaction_id="tx-1")
    )
    charge = book.save(charge, charge.adding(METHOD_LINK, phone_last4=None, now=NOW))
    charge = book.save(
        charge,
        charge.created(
            2, expires_at=NOW + INSTRUMENT_LIFETIME, link_id="link-1", link_url="https://pey/l/1"
        ),
    )
    charge = book.save(charge, charge.adding(METHOD_QR, phone_last4=None, now=NOW))
    charge = book.save(charge, charge.not_created(3, FAILURE_OUTCOME_UNKNOWN))

    assert book.get(charge.charge_id) == charge
    assert [i.state for i in charge.instruments] == [STATE_ACTIVE, STATE_ACTIVE, STATE_FAILED]
    assert (charge.version, charge.current, charge.status) == (6, 2, STATUS_PENDING)


# --- Conditional writes -------------------------------------------------------------


def test_a_write_from_a_stale_read_is_refused(book: ChargeBook) -> None:
    """Two requests read the same charge and both want to add an instrument: one does."""
    charge = started()
    book.open(charge)
    charge = book.save(charge, with_qr(charge))
    one = charge.adding(METHOD_PUSH, phone_last4="4567", now=NOW)
    other = charge.adding(METHOD_LINK, phone_last4=None, now=NOW)

    winner = book.save(charge, one)
    with pytest.raises(ChargeChangedError):
        book.save(charge, other)

    assert book.get(charge.charge_id) == winner
    assert [i.method for i in winner.instruments] == [METHOD_QR, METHOD_PUSH]


def test_a_closed_charge_is_never_written_from_here(backend: Backend, book: ChargeBook) -> None:
    charge = started()
    book.open(charge)
    charge = book.save(charge, with_qr(charge))
    backend.dynamodb.update_item(
        TableName=TABLE_NAME,
        Key={"pk": {"S": f"CHARGE#{charge.charge_id}"}, "sk": {"S": "CHARGE"}},
        UpdateExpression="SET #status = :paid",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":paid": {"S": STATUS_PAID}},
    )

    with pytest.raises(ChargeChangedError):
        book.save(charge, charge.adding(METHOD_PUSH, phone_last4="4567", now=NOW))

    stored = book.get(charge.charge_id)
    assert stored is not None
    assert (stored.status, len(stored.instruments)) == (STATUS_PAID, 1)


def test_an_open_charge_is_listed_by_expiry_for_the_sweeper(
    backend: Backend, book: ChargeBook
) -> None:
    charge = started()
    book.open(charge)
    later = NOW + timedelta(minutes=9)
    charge = book.save(charge, with_qr(charge, expires_at=later))

    listed = backend.dynamodb.query(
        TableName=TABLE_NAME,
        IndexName="gsi1",
        KeyConditionExpression="gsi1pk = :open AND gsi1sk < :until",
        ExpressionAttributeValues={
            ":open": {"S": OPEN_INDEX_PARTITION},
            ":until": {"S": f"{int(later.timestamp()) + 1:012d}"},
        },
    )["Items"]

    assert [item["pk"]["S"] for item in listed] == [f"CHARGE#{charge.charge_id}"]
    assert listed[0]["gsi1sk"]["S"] == f"{int(later.timestamp()):012d}#{charge.charge_id}"


# --- Instruments --------------------------------------------------------------------


def test_a_created_instrument_becomes_current_and_extends_the_charge() -> None:
    charge = with_qr(started())
    later = NOW + timedelta(minutes=3)
    charge = charge.adding(METHOD_PUSH, phone_last4="4567", now=later)
    charge = charge.created(2, expires_at=later + INSTRUMENT_LIFETIME, transaction_id="tx-1")

    assert charge.current == 2
    assert charge.expires_at == later + INSTRUMENT_LIFETIME
    current = charge.current_instrument
    assert current is not None
    assert (current.method, current.transaction_id, current.phone_last4) == ("push", "tx-1", "4567")


def test_a_charge_whose_first_instrument_fails_is_failed_until_one_works() -> None:
    charge = started().not_created(1, "pey_rejected")
    assert (charge.status, charge.current) == (STATUS_FAILED, 0)
    assert charge.is_open

    charge = charge.adding(METHOD_QR, phone_last4=None, now=NOW)
    charge = with_qr(charge, 2)
    assert (charge.status, charge.current) == (STATUS_PENDING, 2)


def test_a_failed_switch_leaves_the_charge_payable_as_it_was() -> None:
    charge = with_qr(started())
    charge = charge.adding(METHOD_PUSH, phone_last4="4567", now=NOW)
    charge = charge.not_created(2, "pey_rejected")

    assert (charge.status, charge.current) == (STATUS_PENDING, 1)
    assert charge.latest.failure == "pey_rejected"


def test_an_instrument_is_live_until_it_expires() -> None:
    [instrument] = with_qr(started()).instruments
    end = NOW + INSTRUMENT_LIFETIME

    assert instrument.is_live(NOW)
    assert instrument.is_live(end - timedelta(seconds=1))
    assert not instrument.is_live(end)
    assert not instrument.is_live(end - timedelta(seconds=30), margin=REUSE_MARGIN)
    assert not started().latest.is_live(NOW)


def test_a_qr_is_reused_while_it_has_time_left_and_a_link_always() -> None:
    charge = with_qr(started())
    charge = charge.adding(METHOD_LINK, phone_last4=None, now=NOW)
    charge = charge.created(
        2, expires_at=NOW + INSTRUMENT_LIFETIME, link_id="l", link_url="https://pey/l"
    )
    almost_over = NOW + INSTRUMENT_LIFETIME - timedelta(seconds=30)
    long_after = NOW + timedelta(hours=1)

    qr = charge.reusable(METHOD_QR, NOW)
    assert qr is not None
    assert qr.number == 1
    assert charge.reusable(METHOD_QR, almost_over) is None
    # Pey never expires a link: a second one would be a second thing to pay.
    link = charge.reusable(METHOD_LINK, long_after)
    assert link is not None
    assert link.number == 2
    assert charge.reusable(METHOD_PUSH, NOW) is None


def test_going_back_to_an_old_link_gives_it_a_new_life() -> None:
    charge = started(method=METHOD_LINK)
    charge = charge.created(
        1, expires_at=NOW + INSTRUMENT_LIFETIME, link_id="l", link_url="https://pey/l"
    )
    charge = with_qr(charge.adding(METHOD_QR, phone_last4=None, now=NOW), 2)
    later = NOW + timedelta(minutes=8)

    back = charge.back_to(1, now=later)

    assert back.current == 1
    link = back.current_instrument
    assert link is not None
    assert link.expires_at == later + INSTRUMENT_LIFETIME
    assert back.expires_at == later + INSTRUMENT_LIFETIME


def test_going_back_to_a_live_qr_changes_no_expiry() -> None:
    charge = with_qr(started())
    charge = charge.adding(METHOD_PUSH, phone_last4="4567", now=NOW)
    charge = charge.created(2, expires_at=NOW + INSTRUMENT_LIFETIME, transaction_id="tx")

    back = charge.back_to(1, now=NOW + timedelta(minutes=1))

    assert back.current == 1
    assert back.expires_at == charge.expires_at
    assert back.instruments == charge.instruments


def test_only_a_created_instrument_can_be_gone_back_to() -> None:
    charge = started().not_created(1, "pey_rejected")

    with pytest.raises(ValueError, match="created instrument"):
        charge.back_to(1, now=NOW)
    with pytest.raises(ValueError, match="no such instrument"):
        charge.not_created(7, "pey_rejected")


# --- A push that may be on a phone ----------------------------------------------------


def test_a_live_push_may_reach_a_phone_until_it_expires() -> None:
    charge = started(method=METHOD_PUSH)
    charge = charge.created(1, expires_at=NOW + INSTRUMENT_LIFETIME, transaction_id="tx")

    assert charge.push_that_may_reach_a_phone(NOW) is not None
    assert charge.push_that_may_reach_a_phone(NOW + INSTRUMENT_LIFETIME) is None


@pytest.mark.parametrize("failure", [FAILURE_OUTCOME_UNKNOWN, FAILURE_ABANDONED])
def test_a_push_with_an_unknown_outcome_is_assumed_to_be_on_the_phone(failure: str) -> None:
    charge = started(method=METHOD_PUSH).not_created(1, failure)
    worst_case = CREATION_TIMEOUT + INSTRUMENT_LIFETIME

    assert charge.push_that_may_reach_a_phone(NOW) is not None
    assert charge.push_that_may_reach_a_phone(NOW + worst_case - timedelta(seconds=1)) is not None
    assert charge.push_that_may_reach_a_phone(NOW + worst_case) is None


def test_a_push_pey_refused_or_a_qr_never_reaches_a_phone() -> None:
    refused = started(method=METHOD_PUSH).not_created(1, "pey_rejected")
    unknown_qr = started().not_created(1, FAILURE_OUTCOME_UNKNOWN)

    assert refused.push_that_may_reach_a_phone(NOW) is None
    assert unknown_qr.push_that_may_reach_a_phone(NOW) is None
    # While it is being created, a push counts as possibly sent.
    assert started(method=METHOD_PUSH).push_that_may_reach_a_phone(NOW) is not None


# --- Invocations that died, and charges that ran out of time ------------------------


def test_an_instrument_is_being_created_for_a_minute_and_abandoned_after() -> None:
    charge = started()
    just_before = NOW + CREATION_TIMEOUT - timedelta(seconds=1)

    assert charge.being_created(just_before) is not None
    assert charge.abandoned(just_before) is None
    assert charge.being_created(NOW + CREATION_TIMEOUT) is None
    assert charge.abandoned(NOW + CREATION_TIMEOUT) == charge.latest
    assert with_qr(charge).abandoned(NOW + timedelta(hours=1)) is None


def test_a_charge_takes_instruments_only_while_open_unexpired_and_young() -> None:
    charge = with_qr(started())
    extended = replace(charge, expires_at=NOW + timedelta(hours=1))

    assert charge.accepts_instruments(NOW)
    assert not charge.accepts_instruments(NOW + INSTRUMENT_LIFETIME)
    assert extended.accepts_instruments(NOW + SWITCH_WINDOW - timedelta(seconds=1))
    assert not extended.accepts_instruments(NOW + SWITCH_WINDOW)
    assert not replace(charge, status=STATUS_PAID).accepts_instruments(NOW)
