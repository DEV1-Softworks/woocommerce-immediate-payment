"""What the client puts on the wire, and what it refuses to send."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest

from pey_client import (
    PeyClient,
    PeyConfigurationError,
    PeyValidationError,
    normalize_concept,
)
from tests.pey_client.support import API_KEY, Script, json_response

QR = json_response(201, {"id": "AB12CD34EF", "qrString": '{"IDC":"AB12CD34EF"}'})
PUSH = json_response(200, {"transactionId": "01J5KXYZ1234567890ABCD", "codiId": "1234"})
LINK = json_response(200, {"id": "01HXYZ", "url": "https://app.pey.mx/payment-link/01HXYZ"})
PAGE = json_response(200, {"items": [], "nextToken": None})

PHONE = "5512345678"


def qr_arguments(**overrides: Any) -> dict[str, Any]:
    return {
        "amount": Decimal("150.50"),
        "concept": "Pedido 1001",
        "expiration_seconds": 600,
        **overrides,
    }


def push_arguments(**overrides: Any) -> dict[str, Any]:
    return {
        "amount": Decimal("150.50"),
        "phone_number": PHONE,
        "concept": "Pedido 1001",
        "expiration_seconds": 360,
        **overrides,
    }


def link_arguments(**overrides: Any) -> dict[str, Any]:
    return {
        "amount": Decimal("150.50"),
        "success_url": "https://tienda.example/gracias",
        "back_url": "https://tienda.example/pago",
        **overrides,
    }


def test_every_request_is_authenticated_and_goes_to_the_production_api() -> None:
    script = Script(PAGE)

    with script.client() as client:
        client.validate_api_key()

    request = script.requests[0]
    assert request.method == "GET"
    assert str(request.url) == "https://api.pey.mx/transaction/api-key"
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    assert request.headers["accept"] == "application/json"
    assert request.headers["user-agent"] == "cobro-inmediato-backend"
    assert request.content == b""


def test_timeouts_are_five_seconds_to_connect_and_fifteen_in_total() -> None:
    script = Script(QR)

    script.client().create_qr(**qr_arguments())

    assert script.requests[0].extensions["timeout"] == {
        "connect": 5.0,
        "read": 15.0,
        "write": 15.0,
        "pool": 15.0,
    }


def test_create_qr_sends_the_documented_body() -> None:
    script = Script(QR)

    qr = script.client().create_qr(
        **qr_arguments(reference="1001", metadata={"charge_id": "chg_1"})
    )

    request = script.requests[0]
    assert (request.method, request.url.path) == ("POST", "/codi/qr")
    assert request.headers["content-type"] == "application/json"
    assert script.body() == {
        "amount": 150.5,
        "concept": "Pedido 1001",
        "expiration": 600,
        "numRef": "1001",
        "metadata": {"charge_id": "chg_1"},
    }
    assert (qr.id, qr.qr_string) == ("AB12CD34EF", '{"IDC":"AB12CD34EF"}')


def test_the_qr_image_is_never_requested() -> None:
    script = Script(QR)

    script.client().create_qr(**qr_arguments())

    assert set(script.body()) == {"amount", "concept", "expiration", "numRef"}
    assert script.body()["numRef"] == "0"


@pytest.mark.parametrize(
    ("amount", "on_the_wire"),
    [
        (Decimal("150.50"), b'"amount":150.50'),
        (Decimal(1), b'"amount":1.00'),
        (Decimal("0.01"), b'"amount":0.01'),
        (Decimal("0.1") + Decimal("0.2"), b'"amount":0.30'),
        (Decimal("999999.99"), b'"amount":999999.99'),
    ],
)
def test_amounts_go_out_as_exact_numbers_with_two_decimals(
    amount: Decimal, on_the_wire: bytes
) -> None:
    script = Script(QR)

    script.client().create_qr(**qr_arguments(amount=amount))

    assert on_the_wire in script.requests[0].content


def test_create_push_sends_the_documented_body() -> None:
    script = Script(PUSH)

    push = script.client().create_push(**push_arguments(metadata={"charge_id": "chg_1"}))

    request = script.requests[0]
    assert (request.method, request.url.path) == ("POST", "/codi/pn")
    assert script.body() == {
        "amount": 150.5,
        "phoneNumber": PHONE,
        "concept": "Pedido 1001",
        "expiration": 360,
        "numRef": "0",
        "metadata": {"charge_id": "chg_1"},
    }
    assert push.transaction_id == "01J5KXYZ1234567890ABCD"
    assert push.codi_id == "1234"


def test_create_payment_link_asks_for_one_exact_payment_without_tip() -> None:
    script = Script(LINK)

    link = script.client().create_payment_link(
        **link_arguments(client_reference_id="chg_1", metadata={"charge_id": "chg_1"})
    )

    request = script.requests[0]
    assert (request.method, request.url.path) == ("POST", "/payment-link/create")
    assert script.body() == {
        "amount": 150.5,
        "successUrl": "https://tienda.example/gracias",
        "backUrl": "https://tienda.example/pago",
        "hasTip": False,
        "isMultiplePayments": False,
        "clientReferenceId": "chg_1",
        "metadata": {"charge_id": "chg_1"},
    }
    assert link.url == "https://app.pey.mx/payment-link/01HXYZ"


def test_lookups_use_the_documented_paths() -> None:
    transaction = json_response(200, {"id": "01TX", "status": "PENDING", "amount": 1})
    link = json_response(200, {"id": "01LINK", "status": "PENDING", "amount": 1})

    script = Script(transaction)
    script.client().get_transaction("01HXYZTXN1234567890ABCDE00")
    assert script.requests[0].url.path == "/transaction/01HXYZTXN1234567890ABCDE00"

    script = Script(PAGE)
    script.client().list_qr_transactions("AB12CD34EF")
    assert script.requests[0].url.path == "/transaction/codi/qr/AB12CD34EF"
    assert script.requests[0].url.query == b""

    script = Script(link)
    script.client().get_payment_link("01KRFJJYPMP24MF3EFX1043RNC")
    assert script.requests[0].url.path == "/payment-link/01KRFJJYPMP24MF3EFX1043RNC"


def test_the_pagination_token_is_sent_url_encoded() -> None:
    script = Script(PAGE)

    script.client().list_qr_transactions("AB12CD34EF", next_token="eyJQSyI6+/==&x=1")

    assert script.requests[0].url.params["nextToken"] == "eyJQSyI6+/==&x=1"
    assert b"&x=1" not in script.requests[0].url.query


# --- Arguments that never leave the process ------------------------------------

Call = Callable[[PeyClient], object]

INVALID_CALLS: dict[str, Call] = {
    "amount zero would let the payer choose": lambda c: c.create_qr(
        **qr_arguments(amount=Decimal(0))
    ),
    "amount negative": lambda c: c.create_qr(**qr_arguments(amount=Decimal("-1"))),
    "amount with a third decimal": lambda c: c.create_qr(**qr_arguments(amount=Decimal("1.005"))),
    "amount as float": lambda c: c.create_qr(**qr_arguments(amount=1.5)),
    "amount as int": lambda c: c.create_qr(**qr_arguments(amount=1)),
    "amount as text": lambda c: c.create_qr(**qr_arguments(amount="1.00")),
    "amount not a number": lambda c: c.create_qr(**qr_arguments(amount=Decimal("NaN"))),
    "amount infinite": lambda c: c.create_qr(**qr_arguments(amount=Decimal("Infinity"))),
    "push above a million": lambda c: c.create_push(**push_arguments(amount=Decimal("1000000.01"))),
    "expiration zero means never": lambda c: c.create_qr(**qr_arguments(expiration_seconds=0)),
    "expiration under six minutes": lambda c: c.create_qr(**qr_arguments(expiration_seconds=359)),
    "expiration as text": lambda c: c.create_qr(**qr_arguments(expiration_seconds="600")),
    "expiration as bool": lambda c: c.create_qr(**qr_arguments(expiration_seconds=True)),
    "push expiration under six minutes": lambda c: c.create_push(
        **push_arguments(expiration_seconds=300)
    ),
    "concept empty": lambda c: c.create_qr(**qr_arguments(concept="")),
    "concept blank": lambda c: c.create_qr(**qr_arguments(concept="   ")),
    "concept of 41 characters": lambda c: c.create_qr(**qr_arguments(concept="x" * 41)),
    "concept with accents": lambda c: c.create_qr(**qr_arguments(concept="Año nuevo")),
    "concept with a line break": lambda c: c.create_qr(**qr_arguments(concept="Pedido\n1")),
    "push concept of 41 characters": lambda c: c.create_push(**push_arguments(concept="x" * 41)),
    "reference empty": lambda c: c.create_qr(**qr_arguments(reference="")),
    "reference of 8 digits": lambda c: c.create_qr(**qr_arguments(reference="12345678")),
    "reference with a letter": lambda c: c.create_qr(**qr_arguments(reference="12a")),
    "reference as int": lambda c: c.create_qr(**qr_arguments(reference=123)),
    "phone of 9 digits": lambda c: c.create_push(**push_arguments(phone_number="551234567")),
    "phone with country code": lambda c: c.create_push(
        **push_arguments(phone_number="+525512345678")
    ),
    "phone with spaces": lambda c: c.create_push(**push_arguments(phone_number="55 1234 5678")),
    "phone with a trailing line break": lambda c: c.create_push(
        **push_arguments(phone_number="5512345678\n")
    ),
    "success url over http": lambda c: c.create_payment_link(
        **link_arguments(success_url="http://tienda.example/gracias")
    ),
    "back url over http": lambda c: c.create_payment_link(
        **link_arguments(back_url="http://tienda.example/pago")
    ),
    "url with another scheme": lambda c: c.create_payment_link(
        **link_arguments(success_url="javascript:alert(1)")
    ),
    "url without host": lambda c: c.create_payment_link(**link_arguments(back_url="https:///x")),
    "url with a space": lambda c: c.create_payment_link(
        **link_arguments(back_url="https://tienda.example/a b")
    ),
    "url too long": lambda c: c.create_payment_link(
        **link_arguments(back_url="https://tienda.example/" + "a" * 2048)
    ),
    "client reference too long": lambda c: c.create_payment_link(
        **link_arguments(client_reference_id="x" * 256)
    ),
    "metadata with 51 pairs": lambda c: c.create_qr(
        **qr_arguments(metadata={f"k{i}": "v" for i in range(51)})
    ),
    "metadata key of 41 characters": lambda c: c.create_qr(
        **qr_arguments(metadata={"k" * 41: "v"})
    ),
    "metadata empty key": lambda c: c.create_qr(**qr_arguments(metadata={"": "v"})),
    "metadata value of 501 characters": lambda c: c.create_qr(
        **qr_arguments(metadata={"k": "v" * 501})
    ),
    "metadata value that is not text": lambda c: c.create_qr(**qr_arguments(metadata={"k": 1})),
    "transaction id that climbs the path": lambda c: c.get_transaction("../api-key"),
    "transaction id with a slash": lambda c: c.get_transaction("01TX/extra"),
    "transaction id with a query": lambda c: c.get_transaction("01TX?x=1"),
    "transaction id empty": lambda c: c.get_transaction(""),
    "qr id with a space": lambda c: c.list_qr_transactions("AB12 CD34"),
    "link id with a percent escape": lambda c: c.get_payment_link("01LINK%2F.."),
}


@pytest.mark.parametrize("name", INVALID_CALLS)
def test_an_invalid_argument_is_refused_before_anything_is_sent(name: str) -> None:
    script = Script(QR)

    with pytest.raises(PeyValidationError):
        INVALID_CALLS[name](script.client())

    assert script.requests == []


def test_a_validation_error_never_repeats_the_value_it_refused() -> None:
    script = Script(PUSH)

    with pytest.raises(PeyValidationError) as phone_error:
        script.client().create_push(**push_arguments(phone_number="55123456789"))
    with pytest.raises(PeyValidationError) as url_error:
        script.client().create_payment_link(
            **link_arguments(back_url="http://tienda.example/pago?token=abc")
        )

    assert "55123456789" not in str(phone_error.value)
    assert "tienda.example" not in str(url_error.value)
    assert "back_url" in str(url_error.value)


@pytest.mark.parametrize("key", ["", " ", "has space", "line\nbreak", "ñandú", "k" * 513])
def test_an_unusable_api_key_is_refused_without_being_echoed(key: str) -> None:
    with pytest.raises(PeyConfigurationError) as error:
        PeyClient(key)

    if key.strip():
        assert key not in str(error.value)


def test_an_api_key_that_is_not_text_is_refused() -> None:
    with pytest.raises(PeyConfigurationError):
        PeyClient(None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("text", "concept"),
    [
        ("Pedido 1001", "Pedido 1001"),
        ("Pedido #1001 — Café Ñandú", "Pedido #1001 Cafe Nandu"),
        ("  Pedido\t1001\n en  línea ", "Pedido 1001 en linea"),
        ("Tienda 日本語 1", "Tienda 1"),
        ("x" * 60, "x" * 40),
        ("a" * 39 + " bcd", "a" * 39),
    ],
)
def test_normalize_concept_makes_text_acceptable(text: str, concept: str) -> None:
    normalized = normalize_concept(text)

    assert normalized == concept
    script = Script(QR)
    script.client().create_qr(**qr_arguments(concept=normalized))
    assert script.body()["concept"] == concept


@pytest.mark.parametrize("text", ["", "   ", "日本語", "\n\t"])
def test_normalize_concept_fails_when_nothing_usable_is_left(text: str) -> None:
    with pytest.raises(PeyValidationError):
        normalize_concept(text)
