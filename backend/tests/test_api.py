"""What the HTTP handlers share."""

import json
import traceback
from http import HTTPStatus
from typing import Any

import pytest

from cobro_inmediato.api import ApiError, UnhandledError, error_response, guarded, json_object

SECRET = "a-credential-THAT-MUST-NOT-LEAK-0123456789"  # gitleaks:allow


def test_a_json_object_with_the_expected_fields_is_returned() -> None:
    body = json.dumps({"a": 1, "b": "two"}).encode()

    assert json_object(body, max_bytes=100, required=("a",), optional=("b", "c")) == {
        "a": 1,
        "b": "two",
    }


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        (b"x" * 101, 413, "body_too_large"),
        (b"", 400, "invalid_request"),
        (b"{", 400, "invalid_request"),
        (b"\xff\xfe", 400, "invalid_request"),
        (b"[1, 2]", 400, "invalid_request"),
        (b"{}", 400, "invalid_request"),
        (b'{"a": 1, "zzz": 2}', 400, "invalid_request"),
    ],
)
def test_anything_else_is_a_client_error(body: bytes, status: int, code: str) -> None:
    with pytest.raises(ApiError) as error:
        json_object(body, max_bytes=100, required=("a",))

    assert (error.value.status.value, error.value.code) == (status, code)


def test_a_refused_body_is_not_carried_by_the_error() -> None:
    """A JSONDecodeError keeps the whole document: it must not be chained."""
    body = ('{"pey_api_key": "' + SECRET + '", ').encode()

    with pytest.raises(ApiError) as error:
        json_object(body, max_bytes=1000)

    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    assert SECRET not in f"{error.value!s}{error.value!r}{error.value.message}"


def test_unknown_field_names_are_reported_shortened_and_never_their_values() -> None:
    body = json.dumps({"x" * 500: SECRET, **{f"field{i}": SECRET for i in range(20)}}).encode()

    with pytest.raises(ApiError) as error:
        json_object(body, max_bytes=10_000)

    assert SECRET not in error.value.message
    assert len(error.value.message) < 300


def test_an_error_response_has_a_code_a_message_and_no_cache() -> None:
    response = error_response(
        ApiError(HTTPStatus.FORBIDDEN, "forbidden", "No.", headers={"Retry-After": "60"})
    )

    assert response.status_code == 403
    assert json.loads(str(response.body)) == {"error": {"code": "forbidden", "message": "No."}}
    assert response.headers == {
        "Content-Type": "application/json",
        "Cache-Control": "no-store",
        "Retry-After": "60",
    }


def test_guarded_returns_what_the_handler_returns() -> None:
    assert guarded(lambda: {"statusCode": 200}) == {"statusCode": 200}


def test_guarded_replaces_an_exception_with_its_name_and_place() -> None:
    def crash() -> dict[str, Any]:
        request = {"pey_api_key": SECRET}
        try:
            json.loads("{" + SECRET)
        except ValueError as error:
            raise RuntimeError(f"could not handle {request}") from error
        return {}

    with pytest.raises(UnhandledError) as error:
        guarded(crash)

    assert str(error.value).startswith("RuntimeError at test_api.py:")
    assert SECRET not in str(error.value)
    assert error.value.__cause__ is None
    assert error.value.__context__ is None
    # Its traceback stops at guarded(): the frames that held the request are gone.
    frames = [frame.name for frame in traceback.extract_tb(error.value.__traceback__)]
    assert frames[-1] == "guarded"
    assert "crash" not in frames


def test_guarded_keeps_the_message_of_errors_known_to_be_safe() -> None:
    class SafeError(Exception):
        pass

    def crash() -> dict[str, Any]:
        raise SafeError("kms:Decrypt: AccessDeniedException")

    with pytest.raises(UnhandledError, match=r"SafeError at .*: kms:Decrypt: AccessDenied"):
        guarded(crash, safe=(SafeError,))
    with pytest.raises(UnhandledError) as error:
        guarded(crash)
    assert "AccessDenied" not in str(error.value)
