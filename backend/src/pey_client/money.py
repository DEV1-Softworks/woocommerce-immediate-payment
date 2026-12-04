"""Conversions between pesos (``Decimal``) and centavos (``int``).

The backend stores and compares amounts in integer centavos. Pey speaks pesos, so the
conversion happens here, at the edge, and never through a ``float``.
"""

from decimal import Decimal

CENTAVOS_PER_PESO = 100
_CENTAVO = Decimal("0.01")


def to_centavos(pesos: Decimal) -> int:
    """Return ``pesos`` as whole centavos.

    Raises ``ValueError`` when the amount is not finite or has a fraction of a centavo:
    rounding money silently would hide a mismatch between a charge and its payment.
    """
    if not isinstance(pesos, Decimal):
        raise TypeError("pesos must be a Decimal")
    if not pesos.is_finite():
        raise ValueError("the amount must be finite")
    centavos = pesos * CENTAVOS_PER_PESO
    if centavos != centavos.to_integral_value():
        raise ValueError("the amount has a fraction of a centavo")
    return int(centavos)


def from_centavos(centavos: int) -> Decimal:
    """Return whole ``centavos`` as pesos with exactly two decimals."""
    if isinstance(centavos, bool) or not isinstance(centavos, int):
        raise TypeError("centavos must be an int")
    return (Decimal(centavos) / CENTAVOS_PER_PESO).quantize(_CENTAVO)
