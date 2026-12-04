"""Contract tests against Pey's own description of its API.

``pey-openapi.json`` is an unmodified copy of https://docs.pey.mx/openapi.json. Pey has no
sandbox and nothing here may call the real API, so this file is what keeps the client and
the fake honest:

- every request the client builds is valid under the request schema Pey publishes;
- every success example Pey publishes is parsed into the values the backend relies on;
- every error example Pey publishes maps to the right exception;
- every response of ``FakePeyApi`` is valid under the response schema of the real endpoint.

To follow a change in Pey's API: run ``make pey-spec-diff``, review what changed, replace
the snapshot, update ``SPEC_VERSION`` and fix whatever these tests then report.
"""

import json
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from jsonschema import Draft202012Validator

from pey_client import (
    FakePeyApi,
    FakePeyClient,
    PeyApiError,
    PeyAuthError,
    PeyClient,
    PeyError,
    PeyForbiddenError,
    PeyNotFoundError,
    PeyRateLimitError,
    PeyRequestError,
    PeyServerError,
    _validation,
)
from pey_client.client import API_BASE_URL
from tests.pey_client.support import API_KEY, Script, json_response

SPEC_VERSION = "2026-10-20"
SPEC: dict[str, Any] = json.loads(
    (Path(__file__).parent / "pey-openapi.json").read_text(encoding="utf-8")
)

Call = Callable[[PeyClient], Any]

QR_ARGUMENTS: dict[str, Any] = {
    "amount": Decimal("150.50"),
    "concept": "Pedido 1001",
    "expiration_seconds": 600,
}
PUSH_ARGUMENTS: dict[str, Any] = {
    **QR_ARGUMENTS,
    "phone_number": "5512345678",
    "expiration_seconds": 360,
}
LINK_ARGUMENTS: dict[str, Any] = {
    "amount": Decimal("150.50"),
    "success_url": "https://tienda.example/gracias",
    "back_url": "https://tienda.example/pago",
}
FULL_METADATA = {f"key_{index}": "v" * 500 for index in range(50)}

# Every operation the client performs: (method, path in the spec) -> a call that makes it.
OPERATIONS: dict[tuple[str, str], Call] = {
    ("post", "/codi/qr"): lambda c: c.create_qr(**QR_ARGUMENTS),
    ("post", "/codi/pn"): lambda c: c.create_push(**PUSH_ARGUMENTS),
    ("post", "/payment-link/create"): lambda c: c.create_payment_link(**LINK_ARGUMENTS),
    ("get", "/payment-link/{id}"): lambda c: c.get_payment_link("01KRFJJYPMP24MF3EFX1043RNC"),
    ("get", "/transaction/{id}"): lambda c: c.get_transaction("01HXYZTXN1234567890ABCDE00"),
    ("get", "/transaction/api-key"): lambda c: c.validate_api_key(),
    ("get", "/transaction/codi/qr/{id}"): lambda c: c.list_qr_transactions("AB12CD34EF"),
}

# The same operations with every optional argument at its documented limit.
REQUEST_VARIANTS: dict[str, tuple[tuple[str, str], Call]] = {
    "qr, minimal": (("post", "/codi/qr"), OPERATIONS["post", "/codi/qr"]),
    "qr, one centavo": (
        ("post", "/codi/qr"),
        lambda c: c.create_qr(**{**QR_ARGUMENTS, "amount": Decimal("0.01")}),
    ),
    "qr, everything at its limit": (
        ("post", "/codi/qr"),
        lambda c: c.create_qr(
            amount=Decimal("999999.99"),
            concept="x" * 40,
            expiration_seconds=86400,
            reference="9999999",
            metadata=FULL_METADATA,
        ),
    ),
    "push, minimal": (("post", "/codi/pn"), OPERATIONS["post", "/codi/pn"]),
    "push, everything at its limit": (
        ("post", "/codi/pn"),
        lambda c: c.create_push(
            amount=Decimal("1000000.00"),
            phone_number="5512345678",
            concept="x" * 40,
            expiration_seconds=86400,
            reference="9999999",
            metadata=FULL_METADATA,
        ),
    ),
    "link, minimal": (("post", "/payment-link/create"), OPERATIONS["post", "/payment-link/create"]),
    "link, everything at its limit": (
        ("post", "/payment-link/create"),
        lambda c: c.create_payment_link(
            **LINK_ARGUMENTS, client_reference_id="r" * 255, metadata=FULL_METADATA
        ),
    ),
}


# --- Reading the spec ------------------------------------------------------------


def operation(method: str, path: str) -> dict[str, Any]:
    found: dict[str, Any] = SPEC["paths"][path][method]
    return found


def request_schema(method: str, path: str) -> dict[str, Any]:
    schema: dict[str, Any] = operation(method, path)["requestBody"]["content"]["application/json"][
        "schema"
    ]
    return schema


def response_content(method: str, path: str, status: int) -> dict[str, Any]:
    content: dict[str, Any] = operation(method, path)["responses"][str(status)]["content"][
        "application/json"
    ]
    return content


def examples(content: dict[str, Any]) -> dict[str, Any]:
    """The examples of a response, whether Pey wrote one or several."""
    if "example" in content:
        return {"example": content["example"]}
    return {name: example["value"] for name, example in content.get("examples", {}).items()}


def spec_path_for(method: str, url_path: str) -> str:
    """The spec path a concrete request path belongs to. Literal paths win over templates."""
    candidates: list[str] = [path for path in SPEC["paths"] if method in SPEC["paths"][path]]
    if url_path in candidates:
        return url_path
    matches = [
        path for path in candidates if re.fullmatch(re.sub(r"\{[^}]+\}", "[^/]+", path), url_path)
    ]
    assert len(matches) == 1, f"{method} {url_path} matches {matches}"
    return matches[0]


def undocumented_properties(schema: dict[str, Any], instance: Any, where: str = "") -> list[str]:
    """Properties of ``instance`` the schema does not mention.

    Pey's schemas allow additional properties everywhere, so plain validation would accept
    a misspelt field. An object the schema leaves open (``metadata``) is not looked into.
    """
    unknown: list[str] = []
    if isinstance(instance, dict) and "properties" in schema:
        for name, value in instance.items():
            if name not in schema["properties"]:
                unknown.append(f"{where}{name}")
            else:
                unknown += undocumented_properties(
                    schema["properties"][name], value, f"{where}{name}."
                )
    elif isinstance(instance, list) and "items" in schema:
        for item in instance:
            unknown += undocumented_properties(schema["items"], item, f"{where}[]")
    return unknown


def assert_conforms(schema: dict[str, Any], instance: Any) -> None:
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(instance)
    assert undocumented_properties(schema, instance) == []


# --- The snapshot ----------------------------------------------------------------


def test_the_snapshot_is_the_version_the_client_was_written_against() -> None:
    assert SPEC["info"]["version"] == SPEC_VERSION
    assert SPEC["openapi"].startswith("3.1")
    assert [server["url"] for server in SPEC["servers"]] == [API_BASE_URL]


def test_pey_authenticates_with_a_bearer_token_on_every_operation_we_use() -> None:
    schemes = SPEC["components"]["securitySchemes"]
    assert [(scheme["type"], scheme["scheme"]) for scheme in schemes.values()] == [
        ("http", "bearer")
    ]
    for method, path in OPERATIONS:
        assert operation(method, path)["security"] == [{name: [] for name in schemes}]


def test_pey_still_has_no_way_to_cancel_refund_or_retry_safely() -> None:
    """The design leans on these gaps (known gaps 11 and 3). If one closes, revisit it."""
    paths = " ".join(SPEC["paths"]).lower()
    for word in ("cancel", "refund", "void", "webhook"):
        assert word not in paths
    assert "idempotency" not in json.dumps(SPEC).lower()


# --- Requests --------------------------------------------------------------------


@pytest.mark.parametrize("key", OPERATIONS, ids=lambda key: f"{key[0]} {key[1]}")
def test_every_operation_of_the_client_exists_in_the_spec(key: tuple[str, str]) -> None:
    method, path = key
    script = Script(json_response(500, {}))

    with pytest.raises(PeyError):
        OPERATIONS[key](script.client())

    request = script.requests[0]
    assert request.method.lower() == method
    assert spec_path_for(method, request.url.path) == path
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    assert (request.content != b"") == ("requestBody" in operation(method, path))


@pytest.mark.parametrize("name", REQUEST_VARIANTS)
def test_request_bodies_are_valid_under_peys_schema(name: str) -> None:
    (method, path), call = REQUEST_VARIANTS[name]
    schema = request_schema(method, path)
    script = Script(json_response(500, {}))

    with pytest.raises(PeyError):
        call(script.client())

    body = script.body()
    assert_conforms(schema, body)
    assert set(schema["required"]) <= set(body)


def test_the_request_schemas_are_strict_enough_to_catch_a_mistake() -> None:
    """Guards the test above: Pey's schemas do reject what we must never send."""
    qr = Draft202012Validator(request_schema("post", "/codi/qr"))
    push = Draft202012Validator(request_schema("post", "/codi/pn"))
    valid_push = {"amount": 1, "phoneNumber": "5512345678"}

    assert qr.is_valid({"amount": 1})
    assert not qr.is_valid({"amount": "1.00"})
    assert not qr.is_valid({"amount": 1, "numRef": "12345678"})
    assert not qr.is_valid({"amount": 1, "metadata": {"nested": {"a": 1}}})
    assert push.is_valid(valid_push)
    assert not push.is_valid({**valid_push, "phoneNumber": "+525512345678"})
    assert not push.is_valid({**valid_push, "expiration": 359})
    assert not push.is_valid({**valid_push, "amount": 0})
    assert not push.is_valid({**valid_push, "amount": 1000000.01})


def test_our_limits_are_the_documented_ones() -> None:
    qr = request_schema("post", "/codi/qr")["properties"]
    push = request_schema("post", "/codi/pn")["properties"]
    link = request_schema("post", "/payment-link/create")["properties"]

    assert push["expiration"]["minimum"] == _validation.MIN_EXPIRATION_SECONDS
    # For a QR the minimum is only in the prose, next to "0 means no expiration".
    assert (
        f"Minimum value when set is {_validation.MIN_EXPIRATION_SECONDS}"
        in (qr["expiration"]["description"])
    )
    assert push["amount"]["maximum"] == _validation.MAX_PUSH_AMOUNT
    assert f"Maximum {_validation.MAX_CONCEPT_LENGTH} characters" in qr["concept"]["description"]
    assert qr["numRef"]["pattern"] == push["numRef"]["pattern"] == "^[0-9]{1,7}$"
    assert push["phoneNumber"]["pattern"] == "^[0-9]{10}$"
    assert link["clientReferenceId"]["maxLength"] == _validation.MAX_CLIENT_REFERENCE_LENGTH
    for properties in (qr, push, link):
        metadata = properties["metadata"]
        assert metadata["maxProperties"] == _validation.MAX_METADATA_PAIRS
        assert metadata["propertyNames"]["maxLength"] == _validation.MAX_METADATA_KEY_LENGTH
        assert (
            metadata["additionalProperties"]["maxLength"] == _validation.MAX_METADATA_VALUE_LENGTH
        )


# --- Success examples ------------------------------------------------------------


def served(method: str, path: str, status: int) -> Script:
    content = response_content(method, path, status)
    (example,) = examples(content).values()
    assert_conforms(content["schema"], example)
    return Script(json_response(status, example))


def test_peys_qr_example_is_parsed() -> None:
    qr = OPERATIONS["post", "/codi/qr"](served("post", "/codi/qr", 201).client())

    assert qr.id == "AB12CD34EF"
    assert json.loads(qr.qr_string)["IDC"] == "AB12CD34EF"


def test_peys_push_example_is_parsed() -> None:
    push = OPERATIONS["post", "/codi/pn"](served("post", "/codi/pn", 200).client())

    assert push.transaction_id == "01J5KXYZ1234567890ABCD"
    assert push.codi_id == "12345678901234567890"


def test_peys_payment_link_example_is_parsed() -> None:
    key = ("post", "/payment-link/create")
    link = OPERATIONS[key](served(*key, 200).client())

    assert link.id == "01HXYZ1234567890ABCDEFGH"
    assert link.url == "https://app.pey.mx/payment-link/01HXYZ1234567890ABCDEFGH"


def test_peys_transaction_example_is_parsed() -> None:
    key = ("get", "/transaction/{id}")
    transaction = OPERATIONS[key](served(*key, 200).client())

    assert transaction.id == "01HXYZTXN1234567890ABCDE00"
    assert transaction.is_paid
    assert transaction.amount == Decimal("102.5")
    assert transaction.base_amount == Decimal(100)
    assert transaction.currency == "MXN"
    assert transaction.payment_method == "CODI"
    assert transaction.payable_type == "API_CODI_PN"
    assert transaction.payable_id == "01HXYZ1234567890ABCDEFGH00"
    assert transaction.date_created == datetime.fromtimestamp(1704067200, tz=UTC)
    assert transaction.date_paid == datetime.fromtimestamp(1704067260, tz=UTC)
    assert transaction.tracking_key == "0192191042"
    assert transaction.external_metadata == {
        "orderId": "12345",
        "customerEmail": "customer@example.com",
    }
    # The example carries the payer's CLABE; the model has no place for it.
    assert "000000000000000000" not in repr(transaction)


def test_peys_qr_transactions_example_is_parsed() -> None:
    key = ("get", "/transaction/codi/qr/{id}")
    page = OPERATIONS[key](served(*key, 200).client())

    (transaction,) = page.items
    assert transaction.is_paid
    assert transaction.amount == transaction.base_amount == Decimal(100)
    assert transaction.payable_type is None  # not part of this listing
    assert transaction.external_metadata["orderId"] == "12345"
    assert page.next_token is not None
    assert page.next_token.startswith("eyJQSyI6")


def test_peys_payment_link_details_example_is_parsed() -> None:
    key = ("get", "/payment-link/{id}")
    link = OPERATIONS[key](served(*key, 200).client())

    assert link.id == "01KRFJJYPMP24MF3EFX1043RNC"
    assert link.status == "PAID"
    assert link.amount == Decimal(100)
    assert link.remaining_amount == Decimal(0)
    assert link.client_reference_id == "order-12345"
    assert link.metadata == {
        "orderId": "12345",
        "customerEmail": "customer@example.com",
        "isGift": "false",
    }
    (payment,) = link.payments
    assert payment.transaction_id == "01KRFJKXPJ543PN80P9BJQKGFX"
    assert payment.payment_method == "CARD"
    # Paid by card with a tip and a fee: the total differs from what was charged.
    assert (payment.amount, payment.base_amount) == (Decimal("118.5"), Decimal(100))


def test_peys_key_transactions_example_validates_the_key() -> None:
    key = ("get", "/transaction/api-key")

    assert OPERATIONS[key](served(*key, 200).client()) is None


def test_the_documented_statuses_are_the_ones_the_models_expect() -> None:
    transaction = response_content("get", "/transaction/{id}", 200)["schema"]["properties"]
    link = response_content("get", "/payment-link/{id}", 200)["schema"]["properties"]

    assert transaction["status"]["enum"] == ["PENDING", "PAID"]
    assert set(transaction["payableType"]["enum"]) == {
        "PAYMENT_LINK",
        "API_CODI_QR",
        "API_CODI_PN",
    }
    assert set(link["status"]["enum"]) == {"PENDING", "PROCESSING", "PAID", "PARTIAL"}


# --- Error examples --------------------------------------------------------------

EXPECTED_ERROR: dict[int, type[PeyApiError]] = {
    400: PeyRequestError,
    403: PeyForbiddenError,
    404: PeyNotFoundError,
    429: PeyRateLimitError,
    500: PeyServerError,
    503: PeyServerError,
}


def _documented_errors() -> Iterator[Any]:
    for method, path in OPERATIONS:
        for status, response in operation(method, path)["responses"].items():
            if status.startswith("2"):
                continue
            content = response["content"]["application/json"]
            for name, example in examples(content).items():
                yield pytest.param(
                    (method, path), int(status), example, id=f"{method} {path} {status} {name}"
                )


DOCUMENTED_ERRORS = list(_documented_errors())


@pytest.mark.parametrize(("key", "status", "example"), DOCUMENTED_ERRORS)
def test_every_documented_error_maps_to_an_exception(
    key: tuple[str, str], status: int, example: dict[str, Any]
) -> None:
    script = Script(json_response(status, example))

    with pytest.raises(PeyApiError) as error:
        OPERATIONS[key](script.client())

    # Not checked against the schema: one of Pey's own examples has a null requestId where
    # the schema says string. The client accepts both.
    documented = example["error"]
    expected = PeyAuthError if documented["type"] == "AUTH_ERROR" else EXPECTED_ERROR[status]
    assert type(error.value) is expected
    assert error.value.status_code == status
    assert error.value.error_type == documented["type"]
    assert error.value.request_id == documented["requestId"]
    assert documented["message"] not in str(error.value)
    # 429 and 5xx are transient: a GET tries three times, a POST exactly once.
    transient = status in (429, 500, 503)
    assert len(script.requests) == (3 if transient and key[0] == "get" else 1)


def test_the_error_examples_cover_every_documented_status() -> None:
    covered = {(param.values[0], param.values[1]) for param in DOCUMENTED_ERRORS}
    documented = {
        (key, int(status))
        for key in OPERATIONS
        for status in operation(*key)["responses"]
        if not status.startswith("2")
    }

    assert covered == documented
    assert {status for _, status in documented} == set(EXPECTED_ERROR)


def test_every_documented_error_type_survives_the_log_filter() -> None:
    types = {
        error_type
        for key in OPERATIONS
        for status, response in operation(*key)["responses"].items()
        if not status.startswith("2")
        for error_type in response["content"]["application/json"]["schema"]["properties"]["error"][
            "properties"
        ]["type"]["enum"]
    }
    assert len(types) > 10

    for error_type in types:
        script = Script(
            json_response(400, {"error": {"type": error_type, "requestId": "abc123-def456"}})
        )
        with pytest.raises(PeyApiError) as error:
            OPERATIONS["post", "/codi/qr"](script.client())
        assert error.value.error_type == error_type


def test_no_documented_response_is_an_authentication_failure() -> None:
    """Known gap 1: the day Pey documents a 401, replace the assumption in the client."""
    for path_item in SPEC["paths"].values():
        for described in path_item.values():
            if isinstance(described, dict) and "responses" in described:
                assert "401" not in described["responses"]


# --- The fake --------------------------------------------------------------------


class Recording:
    """A fake Pey that keeps every exchange, so each can be checked against the spec."""

    def __init__(self) -> None:
        self.api = FakePeyApi()
        self.exchanges: list[tuple[str, str, int, Any]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        response = self.api.handle(request)
        self.exchanges.append(
            (
                request.method.lower(),
                request.url.path,
                response.status_code,
                json.loads(response.content),
            )
        )
        return response

    def client(self, api_key: str = "store-a-key") -> PeyClient:
        return PeyClient(api_key, transport=httpx.MockTransport(self.handle), sleep=lambda _: None)

    def raw(self, method: str, path: str, body: Any = None, **params: str) -> int:
        """Send a request the client would refuse to build."""
        request = httpx.Request(
            method,
            f"{API_BASE_URL}{path}",
            json=body,
            params=params or None,
            headers={"Authorization": "Bearer store-a-key"},
        )
        return self.handle(request).status_code


def play_everything(recording: Recording) -> None:
    """Drive the fake through every answer it can give."""
    api = recording.api
    link_arguments = {**LINK_ARGUMENTS, "client_reference_id": "chg_3"}
    metadata = {"charge_id": "chg_1"}

    with recording.client() as client, recording.client("store-b-key") as other:
        # Successes, with and without optional fields.
        qr = client.create_qr(**QR_ARGUMENTS, reference="1001", metadata=metadata)
        client.create_qr(**QR_ARGUMENTS)
        push = client.create_push(**PUSH_ARGUMENTS, metadata=metadata)
        link = client.create_payment_link(**link_arguments, metadata=metadata)
        bare_link = client.create_payment_link(**LINK_ARGUMENTS)
        client.get_transaction(push.transaction_id)
        client.get_payment_link(link.id)
        client.get_payment_link(bare_link.id)
        client.list_qr_transactions(qr.id)
        qr_payment = api.pay_qr(qr.id)
        api.pay_push(push.transaction_id)
        link_payment = api.pay_link(link.id, payment_method="CARD", fee=Decimal("5.25"))
        api.pay_link(bare_link.id)
        for transaction_id in (
            qr_payment.transaction_id,
            push.transaction_id,
            link_payment.transaction_id,
        ):
            client.get_transaction(transaction_id)
        client.get_payment_link(link.id)
        client.get_payment_link(bare_link.id)
        client.list_qr_transactions(qr.id)
        client.validate_api_key()
        for _ in range(80):
            api.pay_qr(qr.id)
        page = client.list_qr_transactions(qr.id)
        client.list_qr_transactions(qr.id, next_token=page.next_token)

        # Errors the client can run into.
        for call in (
            lambda: client.get_transaction("01MISSING"),
            lambda: other.get_transaction(qr_payment.transaction_id),
            lambda: client.list_qr_transactions("MISSING"),
            lambda: client.get_payment_link("01MISSING"),
            lambda: other.get_payment_link(link.id),
            lambda: client.list_qr_transactions(qr.id, next_token="garbage"),
        ):
            with pytest.raises(PeyApiError):
                call()
        with recording.client("nocodi-key") as no_codi:
            for charge in (
                lambda: no_codi.create_qr(**QR_ARGUMENTS),
                lambda: no_codi.create_push(**PUSH_ARGUMENTS),
            ):
                with pytest.raises(PeyRequestError):
                    charge()

    # Errors only a broken caller would trigger.
    qr_body = {"amount": 1, "concept": "x", "expiration": 600}
    push_body = {"amount": 1, "phoneNumber": "5512345678"}
    link_body = {"amount": 1, "successUrl": "https://a.example/", "backUrl": "https://a.example/"}
    rejected = [
        ("/codi/qr", {**qr_body, "amount": -1}),
        ("/codi/qr", {**qr_body, "amount": "1"}),
        ("/codi/qr", {**qr_body, "expiration": 100}),
        ("/codi/qr", {**qr_body, "concept": "x" * 41}),
        ("/codi/qr", {**qr_body, "numRef": "abc"}),
        ("/codi/qr", {**qr_body, "metadata": {"nested": {"a": 1}}}),
        ("/codi/qr", [1, 2, 3]),
        ("/codi/pn", {"amount": 1}),
        ("/codi/pn", {**push_body, "phoneNumber": "123"}),
        ("/codi/pn", {**push_body, "amount": 0}),
        ("/codi/pn", {**push_body, "amount": 1000001}),
        ("/codi/pn", {**push_body, "expiration": 359}),
        ("/payment-link/create", ["not", "an", "object"]),
        ("/payment-link/create", {"amount": 1}),
        ("/payment-link/create", {**link_body, "backUrl": "http://a.example/"}),
        ("/payment-link/create", {**link_body, "amount": 0}),
        ("/payment-link/create", {**link_body, "hasTip": "yes"}),
        ("/payment-link/create", {**link_body, "clientReferenceId": "r" * 256}),
    ]
    for path, body in rejected:
        assert recording.raw("POST", path, body) == 400, (path, body)
    # Accepted by Pey, though the client never sends them.
    assert recording.raw("POST", "/codi/qr", {"amount": 0}) == 201
    assert (
        recording.raw(
            "POST",
            "/codi/qr",
            {"amount": 5, "metadata": {"n": 1, "flag": False, "none": None, "price": 1.5}},
        )
        == 201
    )

    # Failures injected on purpose.
    for status, error_type in (
        (429, "CALL_LIMIT_REACHED"),
        (500, "INTERNAL_SERVER_ERROR"),
        (503, "SERVICE_UNAVAILABLE"),
    ):
        api.fail_next(status, error_type)
        assert recording.raw("POST", "/codi/qr", qr_body) == status
        api.fail_next(status, error_type)
        assert recording.raw("POST", "/codi/pn", push_body) == status


@pytest.fixture(scope="module")
def recording() -> Recording:
    recording = Recording()
    play_everything(recording)
    return recording


def test_every_answer_of_the_fake_is_valid_under_peys_schema(recording: Recording) -> None:
    assert len(recording.exchanges) > 50

    for method, url_path, status, payload in recording.exchanges:
        path = spec_path_for(method, url_path)
        responses = operation(method, path)["responses"]
        assert str(status) in responses, f"{method} {path} never answers {status}"
        schema = response_content(method, path, status)["schema"]
        try:
            assert_conforms(schema, payload)
        except Exception as error:
            raise AssertionError(f"{method} {path} {status}: {payload}") from error
        if status >= 400:
            documented = schema["properties"]["error"]["properties"]["type"]["enum"]
            assert payload["error"]["type"] in documented, f"{method} {path} {status}"
            assert payload["error"]["requestId"]


def test_the_fake_was_exercised_on_every_operation_and_status_it_implements(
    recording: Recording,
) -> None:
    seen = {
        (method, spec_path_for(method, url_path), status)
        for method, url_path, status, _ in recording.exchanges
    }

    assert seen == {
        ("post", "/codi/qr", 201),
        ("post", "/codi/qr", 400),
        ("post", "/codi/qr", 429),
        ("post", "/codi/qr", 500),
        ("post", "/codi/qr", 503),
        ("post", "/codi/pn", 200),
        ("post", "/codi/pn", 400),
        ("post", "/codi/pn", 429),
        ("post", "/codi/pn", 500),
        ("post", "/codi/pn", 503),
        ("post", "/payment-link/create", 200),
        ("post", "/payment-link/create", 400),
        ("get", "/payment-link/{id}", 200),
        ("get", "/payment-link/{id}", 403),
        ("get", "/payment-link/{id}", 404),
        ("get", "/transaction/{id}", 200),
        ("get", "/transaction/{id}", 404),
        ("get", "/transaction/api-key", 200),
        ("get", "/transaction/codi/qr/{id}", 200),
        ("get", "/transaction/codi/qr/{id}", 400),
        ("get", "/transaction/codi/qr/{id}", 404),
    }


def test_the_fake_stores_metadata_as_strings_like_pey() -> None:
    """ "All values are stored and returned as strings (e.g. "123", "false", "null")." """
    api = FakePeyApi()
    request = httpx.Request(
        "POST",
        f"{API_BASE_URL}/codi/qr",
        json={"amount": 5, "metadata": {"n": 123, "flag": False, "none": None, "text": "a"}},
        headers={"Authorization": "Bearer store-a-key"},
    )

    qr_id = json.loads(api.handle(request).content)["id"]

    with FakePeyClient("store-a-key", api=api) as client:
        transaction = client.get_transaction(api.pay_qr(qr_id).transaction_id)
    assert transaction.external_metadata == {
        "n": "123",
        "flag": "false",
        "none": "null",
        "text": "a",
    }
