"""A value that must not be printed, logged or serialized by accident."""

import hmac
from typing import NoReturn, final

_MASK = "Secret(********)"


@final
class Secret:
    """Wraps a secret string so that only an explicit ``reveal()`` hands it out.

    ``str()``, ``repr()``, f-strings and the logger's JSON encoder all show a mask, and the
    object refuses to be pickled or copied. Wrap a secret the moment it enters the process
    and call ``reveal()`` only where it is consumed.
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError("a secret must be a string")
        if not value:
            raise ValueError("a secret cannot be empty")
        self._value = value

    def reveal(self) -> str:
        """Return the secret itself. The caller is now responsible for it."""
        return self._value

    def __repr__(self) -> str:
        return _MASK

    def __str__(self) -> str:
        return _MASK

    def __format__(self, format_spec: str) -> str:
        return _MASK

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Secret):
            return NotImplemented
        # Constant time: comparing secrets must not reveal how much of a guess was right.
        return hmac.compare_digest(self._value.encode(), other._value.encode())

    # Equal secrets would need equal hashes, and a hash is a fingerprint of the value.
    __hash__ = None  # type: ignore[assignment]

    def __reduce__(self) -> NoReturn:
        raise TypeError("a secret cannot be pickled or copied")
