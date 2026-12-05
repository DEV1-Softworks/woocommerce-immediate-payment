"""Pay a local order as its buyer would. Behind ``make simulate-payment ORDER=123``.

    python -m local_adapter.simulate_payment --order 123 [--amount 1.00] [--webhooks 2]

Asks the running local backend to pay the order's charge at the fake Pey and to deliver
Pey's webhook (``local_adapter.fake_pey`` has the details), then waits for the backend to
make up its mind about the charge and says what it decided. It runs next to the backend,
in its container, and works only while the backend uses the fake Pey.
"""

import argparse
import os
import sys
import time
from http import HTTPStatus
from typing import Any

import httpx

from cobro_inmediato.charges import STATUS_PENDING, charge_book
from local_adapter.fake_pey import MAX_WEBHOOKS, PAYMENTS_PATH

WAIT_SECONDS = 20.0
_METHODS = {"qr": "QR", "push": "payment request", "link": "payment link"}


def main(arguments: list[str] | None = None) -> int:
    options = _options(arguments)
    request: dict[str, Any] = {"order_id": options.order, "webhooks": options.webhooks}
    if options.store:
        request["store_id"] = options.store
    if options.amount:
        request["amount"] = options.amount

    paid = _pay(request)
    if paid is None:
        return 1
    _say(
        f"Paid ${paid['amount']} MXN for order {paid['order_id']} "
        f"with its {_METHODS.get(paid['method'], paid['method'])} "
        f"(transaction {paid['transaction_id']})."
    )
    _say(_webhooks(paid["webhooks"]))
    if paid["charge_status"] != STATUS_PENDING:
        _say(
            f"The charge was already {paid['charge_status']}: "
            "this payment is one more, and changes nothing about the order."
        )
    elif paid["webhooks"]:
        status = _settled(paid["charge_id"], within_seconds=options.wait)
        if status == STATUS_PENDING:
            _say(
                f"The charge is still pending after {options.wait:g} s. "
                "See `docker compose -f docker/compose.yml logs backend`."
            )
            return 1
        _say(f"The backend asked Pey and the charge is now: {status}.")
    return 0


def _pay(request: dict[str, Any]) -> dict[str, Any] | None:
    """Ask the local backend for the payment. ``None`` when it was not made, said why."""
    port = os.environ.get("LOCAL_API_PORT", "8787")
    try:
        answer = httpx.post(f"http://localhost:{port}{PAYMENTS_PATH}", json=request, timeout=30)
    except httpx.HTTPError:
        _say("The local backend does not answer. Is it running? Try `make up`.")
        return None
    decoded = _decoded(answer)
    if answer.status_code == HTTPStatus.OK:
        return decoded
    if answer.status_code == HTTPStatus.NOT_FOUND and "error" not in decoded:
        # API Gateway's own 404: the path is not there, because Pey is not the fake one.
        _say(
            "The local backend talks to the real Pey, where only a real payment pays. "
            "`make fake-mode` goes back to the fake one."
        )
    else:
        _say(str(decoded.get("error", {}).get("message") or f"Refused ({answer.status_code})."))
    return None


def _options(arguments: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="simulate_payment",
        description="Pay the charge of a local order at the fake Pey, as its buyer would.",
    )
    parser.add_argument("--order", required=True, help="the number of the store's order")
    parser.add_argument("--store", help="the store's id, when several have that order number")
    parser.add_argument(
        "--amount", help="pay this amount instead of the charge's, e.g. 1.00 (a QR only)"
    )
    parser.add_argument(
        "--webhooks",
        type=int,
        default=1,
        choices=range(MAX_WEBHOOKS + 1),
        help="times Pey's webhook is delivered: 2 for a repeated one, 0 for a lost one",
    )
    parser.add_argument("--wait", type=float, default=WAIT_SECONDS, help=argparse.SUPPRESS)
    return parser.parse_args(arguments)


def _webhooks(answers: list[int]) -> str:
    if not answers:
        return (
            "No webhook was delivered: the backend finds the payment when it next asks Pey "
            "about the charge, at the latest when its time runs out."
        )
    times = "once" if len(answers) == 1 else f"{len(answers)} times, with the same id"
    return f"Pey's webhook was delivered {times}: " + ", ".join(str(code) for code in answers)


def _settled(charge_id: str, *, within_seconds: float) -> str:
    """The status of the charge once it is no longer pending, or after the wait."""
    deadline = time.monotonic() + within_seconds
    while True:
        charge = charge_book().get(charge_id)
        status = STATUS_PENDING if charge is None else charge.status
        if status != STATUS_PENDING or time.monotonic() >= deadline:
            return status
        time.sleep(0.25)


def _decoded(answer: httpx.Response) -> dict[str, Any]:
    try:
        decoded = answer.json()
    except ValueError:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _say(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    sys.exit(main())
