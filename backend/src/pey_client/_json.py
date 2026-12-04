"""JSON for the Pey API with exact decimal amounts.

Pey sends and expects amounts as JSON numbers in pesos (``150.5``). The standard encoder can
only write such a number from a ``float``, and the standard decoder reads it into one, so
both directions go through here: ``Decimal`` in, ``Decimal`` out, and a ``float`` is refused.
"""

import json
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, NoReturn


def dumps(value: object) -> str:
    """Serialize to JSON, writing each ``Decimal`` as a number with all its digits."""
    return "".join(_encode(value))


def loads(data: str | bytes) -> Any:
    """Parse JSON, reading every number with a fraction or an exponent as ``Decimal``."""
    return json.loads(data, parse_float=Decimal, parse_constant=_reject_constant)


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not valid JSON")


def _scalar(value: object) -> str | None:
    """The JSON text of a scalar, or ``None`` when ``value`` is not one."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("a JSON number must be finite")
        return format(value, "f")
    if isinstance(value, float):
        raise TypeError("float is not allowed: amounts must be Decimal")
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, bytes | bytearray):
        raise TypeError("bytes cannot be written as JSON")
    return None


def _encode(value: object) -> list[str]:
    scalar = _scalar(value)
    if scalar is not None:
        return [scalar]
    if isinstance(value, Mapping):
        parts = ["{"]
        for position, (key, item) in enumerate(value.items()):
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings")
            parts.append(("," if position else "") + json.dumps(key) + ":")
            parts.extend(_encode(item))
        parts.append("}")
        return parts
    if isinstance(value, Sequence):
        parts = ["["]
        for position, item in enumerate(value):
            if position:
                parts.append(",")
            parts.extend(_encode(item))
        parts.append("]")
        return parts
    raise TypeError(f"{type(value).__name__} cannot be written as JSON")
