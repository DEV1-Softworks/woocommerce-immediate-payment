"""What the tests of the backend share: a backend on mocked AWS and ways to call it."""

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from cobro_inmediato.credentials import CredentialVault
from cobro_inmediato.secret import Secret
from cobro_inmediato.store_auth import sign_request
from cobro_inmediato.stores import StoreDirectory
from local_adapter.events import HttpRequest
from local_adapter.server import HttpResponse, LocalApi

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_kms import KMSClient

TABLE_NAME = "cobro-inmediato-test"
HOST = "api.cobro-inmediato.test"

# Made up. The tests look for these values in logs, errors and the table.
PEY_API_KEY = "pey-live-key-THAT-MUST-STAY-SECRET-0123456789"  # gitleaks:allow
PEY_WEBHOOK_SECRET = "whsec_UGV5IHdlYmhvb2sgc2VjcmV0IGZvciB0ZXN0cw=="  # gitleaks:allow
SITE_URL = "https://tienda.example"


@dataclass(frozen=True, slots=True)
class ConnectedStore:
    store_id: str
    store_secret: Secret
    notify_secret: Secret


@dataclass(frozen=True, slots=True)
class Answer:
    """An HTTP response, decoded."""

    status: int
    headers: dict[str, str]
    body: bytes

    @property
    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def error_code(self) -> str:
        return str(self.json["error"]["code"])


@dataclass(frozen=True, slots=True)
class Backend:
    dynamodb: "DynamoDBClient"
    kms: "KMSClient"
    directory: StoreDirectory
    vault: CredentialVault
    api: LocalApi

    def request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        signed_by: ConnectedStore | None = None,
        query: str = "",
    ) -> Answer:
        """Send a request through the local API: authorizer first, then the function."""
        raw = json.dumps(body).encode() if isinstance(body, dict) else (body or b"")
        all_headers = {"Host": HOST, "Content-Type": "application/json"}
        if signed_by is not None:
            all_headers.update(
                sign_request(
                    signed_by.store_secret,
                    store_id=signed_by.store_id,
                    method=method,
                    path=path,
                    query=query,
                    body=raw,
                )
            )
        all_headers.update(headers or {})
        return _answer(
            self.api.handle(
                HttpRequest(
                    method=method,
                    path=path,
                    query_string=query,
                    headers=tuple(all_headers.items()),
                    body=raw,
                    source_ip="203.0.113.7",
                )
            )
        )

    def connect(self, code: Secret, **overrides: Any) -> Answer:
        body = {
            "onboarding_code": code.reveal(),
            "pey_api_key": PEY_API_KEY,
            "pey_webhook_secret": PEY_WEBHOOK_SECRET,
            "site_url": SITE_URL,
            **overrides,
        }
        return self.request(
            "POST", "/v1/stores/connect", body={k: v for k, v in body.items() if v is not None}
        )

    def connected_store(self) -> ConnectedStore:
        """Issue a code and connect a new store with it."""
        answer = self.connect(self.directory.issue_onboarding_code().code)
        assert answer.status == 201, answer.body
        return ConnectedStore(
            store_id=answer.json["store_id"],
            store_secret=Secret(answer.json["store_secret"]),
            notify_secret=Secret(answer.json["notify_secret"]),
        )

    def items(self, partition: str) -> list[dict[str, Any]]:
        found = self.dynamodb.query(
            TableName=TABLE_NAME,
            KeyConditionExpression="pk = :pk",
            ExpressionAttributeValues={":pk": {"S": partition}},
        )
        return [dict(item) for item in found["Items"]]

    def everything_stored(self) -> str:
        return repr(self.dynamodb.scan(TableName=TABLE_NAME)["Items"])


def _answer(response: HttpResponse) -> Answer:
    return Answer(
        status=response.status,
        headers={name.lower(): value for name, value in response.headers},
        body=response.body,
    )
