"""Amounts must cross the JSON boundary without ever becoming a float."""

import json
from decimal import Decimal

import pytest

from pey_client import _json, from_centavos, to_centavos


@pytest.mark.parametrize(
    ("amount", "text"),
    [
        (Decimal("150.50"), "150.50"),
        (Decimal("0.01"), "0.01"),
        (Decimal("0.10"), "0.10"),
        (Decimal("1234567.89"), "1234567.89"),
        (Decimal("1E+2"), "100"),
        (Decimal(7), "7"),
    ],
)
def test_a_decimal_is_written_as_a_json_number_with_every_digit(amount: Decimal, text: str) -> None:
    assert _json.dumps({"amount": amount}) == f'{{"amount":{text}}}'


def test_dumps_writes_the_other_json_types_like_the_standard_encoder() -> None:
    value = {
        "text": 'Año "nuevo"\n',
        "count": 3,
        "yes": True,
        "no": False,
        "nothing": None,
        "list": [1, "two", [3]],
        "nested": {"tuple": (1, 2)},
    }

    assert json.loads(_json.dumps(value)) == json.loads(json.dumps(value))


@pytest.mark.parametrize("value", [1.5, {"amount": 0.1}, [float("nan")]])
def test_dumps_refuses_floats(value: object) -> None:
    with pytest.raises(TypeError, match="float"):
        _json.dumps(value)


@pytest.mark.parametrize("value", [Decimal("NaN"), Decimal("Infinity")])
def test_dumps_refuses_numbers_json_cannot_represent(value: Decimal) -> None:
    with pytest.raises(ValueError, match="finite"):
        _json.dumps(value)


@pytest.mark.parametrize("value", [b"bytes", {1: "x"}, {"when": object()}])
def test_dumps_refuses_what_is_not_json(value: object) -> None:
    with pytest.raises(TypeError):
        _json.dumps(value)


def test_loads_reads_fractions_as_decimal_and_integers_as_int() -> None:
    parsed = _json.loads(b'{"amount": 102.5, "base": 100, "tiny": 0.1, "big": 1e3}')

    assert parsed == {
        "amount": Decimal("102.5"),
        "base": 100,
        "tiny": Decimal("0.1"),
        "big": Decimal("1E+3"),
    }
    assert isinstance(parsed["amount"], Decimal)
    assert isinstance(parsed["base"], int)
    # The float 0.1 is not exactly one tenth; the Decimal is.
    assert parsed["tiny"] * 3 == Decimal("0.3")


@pytest.mark.parametrize("text", ['{"amount": NaN}', '{"amount": Infinity}', "not json", ""])
def test_loads_rejects_invalid_json(text: str) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - JSONDecodeError and ours are both ValueError
        _json.loads(text)


@pytest.mark.parametrize(
    ("pesos", "centavos"),
    [("1", 100), ("0.01", 1), ("150.50", 15050), ("1000000", 100_000_000), ("102.5", 10250)],
)
def test_pesos_and_centavos_convert_exactly(pesos: str, centavos: int) -> None:
    assert to_centavos(Decimal(pesos)) == centavos
    assert from_centavos(centavos) == Decimal(pesos)


def test_from_centavos_always_has_two_decimals() -> None:
    assert str(from_centavos(100)) == "1.00"
    assert str(from_centavos(5)) == "0.05"


@pytest.mark.parametrize("pesos", ["0.001", "1.005", "NaN", "Infinity"])
def test_to_centavos_never_rounds(pesos: str) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - the message differs per case
        to_centavos(Decimal(pesos))


def test_money_helpers_refuse_floats() -> None:
    with pytest.raises(TypeError):
        to_centavos(1.5)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        from_centavos(1.0)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        from_centavos(True)
