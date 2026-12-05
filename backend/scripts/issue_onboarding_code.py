#!/usr/bin/env python3
"""Issue an onboarding code for a store. Run by the operator of the backend.

    python scripts/issue_onboarding_code.py --table <TableName>
    python scripts/issue_onboarding_code.py --table <TableName> --store-id st_...

The first form is for a new store. The second lets an existing store connect again, which
replaces its Pey credentials and its secrets: use it when the store lost its secrets, when
its credentials stopped decrypting, and when the merchant wants to charge with another Pey
API key. Nothing else can change a store's key, so a code for an existing store is the
power to decide where that store's buyers pay: check who is asking for it.

The code is printed once and cannot be shown again: only a hash of it is stored. It works
for one connect and expires after 72 hours at most. Send it to the store's administrator
over a private channel. ``TableName`` is an output of the backend stack; the AWS credentials
are whatever your shell provides.
"""

import argparse
import os
import sys
from datetime import timedelta
from pathlib import Path

import boto3

# Run from a checkout, the backend's packages are in ../src.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cobro_inmediato.credentials import TABLE_NAME_VARIABLE
from cobro_inmediato.stores import (
    MAX_CODE_LIFETIME,
    StoreDirectory,
    UnknownStoreError,
)

_MAX_HOURS = int(MAX_CODE_LIFETIME.total_seconds() // 3600)


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Issue a single-use onboarding code for a store.")
    parser.add_argument(
        "--table",
        default=os.environ.get(TABLE_NAME_VARIABLE),
        help=f"DynamoDB table of the backend (default: ${TABLE_NAME_VARIABLE})",
    )
    parser.add_argument(
        "--store-id", help="reconnect this existing store instead of creating a new one"
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=_MAX_HOURS,
        help=f"how long the code is valid, 1 to {_MAX_HOURS} (default: {_MAX_HOURS})",
    )
    options = parser.parse_args(arguments)
    if not options.table:
        parser.error(f"give --table or set {TABLE_NAME_VARIABLE}")
    if not 1 <= options.hours <= _MAX_HOURS:
        parser.error(f"--hours must be between 1 and {_MAX_HOURS}")

    directory = StoreDirectory(table_name=options.table, dynamodb=boto3.client("dynamodb"))
    try:
        issued = directory.issue_onboarding_code(
            store_id=options.store_id, valid_for=timedelta(hours=options.hours)
        )
    except UnknownStoreError:
        print(f"No store has the id {options.store_id}.", file=sys.stderr)
        return 1

    print(f"Store id:         {issued.store_id}" + ("  (reconnecting)" if issued.reconnect else ""))
    print(f"Onboarding code:  {issued.code.reveal()}")
    print(f"Valid until:      {issued.expires_at.isoformat(timespec='seconds')}, for one connect")
    print()
    print("This code is shown once. Send it to the store's administrator over a private channel.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
