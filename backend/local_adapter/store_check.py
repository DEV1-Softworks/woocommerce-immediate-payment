"""A store's first minutes against the running local backend. Used by ``docker/smoke.sh``.

    python scripts/issue_onboarding_code.py | python -m local_adapter.store_check

Reads the operator CLI's output on stdin, connects a throwaway store with that code over
HTTP, and then behaves the way a store's plugin will, and the way an attacker would. One
word is printed per check, in capitals when the check failed. The store is removed again,
so the check can run any number of times.

It needs ``PEY_MODE=fake``: connecting asks Pey whether the API key is real.
"""

import os
import secrets
import sys
from http import HTTPStatus
from typing import Any

import boto3
import httpx

from cobro_inmediato.credentials import TABLE_NAME_VARIABLE
from cobro_inmediato.secret import Secret
from cobro_inmediato.store_auth import new_secret, sign_request

SITE_URL = "http://wordpress"
CODE_LABEL = "Onboarding code:"
_said: list[str] = []


def main() -> int:
    code = _code_in(sys.stdin.read())
    if code is None:
        _say("NO-ONBOARDING-CODE")
        return 1

    port = os.environ.get("LOCAL_API_PORT", "8787")
    with httpx.Client(base_url=f"http://localhost:{port}", timeout=30) as http:
        request = {
            "onboarding_code": code.reveal(),
            "pey_api_key": f"smoke-{secrets.token_urlsafe(24)}",
            "pey_webhook_secret": new_secret().reveal(),
            "site_url": SITE_URL,
        }
        answer = http.post("/v1/stores/connect", json=request)
        if answer.status_code != HTTPStatus.CREATED:
            _say(f"NOT-CONNECTED({answer.status_code})")
            return 1
        connected = answer.json()
        store_id = str(connected["store_id"])
        handed_over = [
            request["pey_api_key"],
            request["pey_webhook_secret"],
            connected["store_secret"],
            connected["notify_secret"],
        ]
        try:
            passed = _behave(http, store_id, Secret(connected["store_secret"]), request)
            passed &= _report("ciphertext-only", _only_ciphertext_stored(store_id, handed_over))
        finally:
            _forget(store_id)
        _say("removed")
    return 0 if passed else 1


def _behave(
    http: httpx.Client, store_id: str, store_secret: Secret, connect_request: dict[str, str]
) -> bool:
    _say("connected")
    path = f"/v1/stores/{store_id}"

    headers = sign_request(store_secret, store_id=store_id, method="GET", path=path)
    first = http.get(path, headers=headers)
    passed = _report(
        "signed-request-accepted",
        first.status_code == HTTPStatus.OK and first.json().get("site_url") == SITE_URL,
    )
    # The same headers again: the request id was used.
    replayed = http.get(path, headers=headers)
    passed &= _report("replay-refused", replayed.status_code == HTTPStatus.FORBIDDEN)
    passed &= _report("unsigned-refused", http.get(path).status_code == HTTPStatus.UNAUTHORIZED)

    # A valid signature over one body, sent with another: the authorizer cannot see the
    # body, so the function behind it has to refuse.
    signed_body = b'{"pey_webhook_secret":"' + new_secret().reveal().encode() + b'"}'
    sent_body = b'{"pey_webhook_secret":"' + new_secret().reveal().encode() + b'"}'
    credentials_path = f"{path}/pey-credentials"
    swapped = http.put(
        credentials_path,
        content=sent_body,
        headers=sign_request(
            store_secret, store_id=store_id, method="PUT", path=credentials_path, body=signed_body
        ),
    )
    passed &= _report("swapped-body-refused", swapped.status_code == HTTPStatus.UNAUTHORIZED)

    again = http.post("/v1/stores/connect", json=connect_request)
    return passed & _report("code-works-once", again.status_code == HTTPStatus.FORBIDDEN)


def _only_ciphertext_stored(store_id: str, handed_over: list[str]) -> bool:
    stored = repr(_items(f"STORE#{store_id}"))
    return "CREDENTIAL#" in stored and not any(value in stored for value in handed_over)


def _forget(store_id: str) -> None:
    """Delete the store, its credentials and the request ids it used."""
    dynamodb = boto3.client("dynamodb")
    table = os.environ[TABLE_NAME_VARIABLE]
    nonces = dynamodb.scan(
        TableName=table,
        FilterExpression="begins_with(pk, :nonces)",
        ExpressionAttributeValues={":nonces": {"S": f"NONCE#{store_id}#"}},
        ConsistentRead=True,
    )["Items"]
    for item in [*_items(f"STORE#{store_id}"), *_items(f"ONBOARDING#{store_id}"), *nonces]:
        dynamodb.delete_item(TableName=table, Key={"pk": item["pk"], "sk": item["sk"]})


def _items(partition: str) -> list[dict[str, Any]]:
    found = boto3.client("dynamodb").query(
        TableName=os.environ[TABLE_NAME_VARIABLE],
        KeyConditionExpression="pk = :pk",
        ExpressionAttributeValues={":pk": {"S": partition}},
        ConsistentRead=True,
    )
    return [dict(item) for item in found["Items"]]


def _code_in(cli_output: str) -> Secret | None:
    for line in cli_output.splitlines():
        if line.startswith(CODE_LABEL):
            return Secret(line.removeprefix(CODE_LABEL).strip())
    return None


def _report(check: str, passed: bool) -> bool:
    _say(check if passed else check.upper())
    return passed


def _say(word: str) -> None:
    sys.stdout.write(f" {word}" if _said else word)
    sys.stdout.flush()
    _said.append(word)


if __name__ == "__main__":
    sys.exit(main())
