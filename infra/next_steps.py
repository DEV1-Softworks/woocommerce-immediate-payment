#!/usr/bin/env python3
"""Says what to do after `make deploy`, with the values the deployment printed.

    python next_steps.py cdk.out/outputs.json

The file is what `cdk deploy --outputs-file` writes: the outputs of each deployed stack.
None of them is a secret, and neither is anything printed here.
"""

import json
import sys
from pathlib import Path

BACKEND_STACK = "CobroInmediatoBackend"
DEMO_STORE_STACK = "CobroInmediatoDemoStore"

# arn:partition:service:region:account:resource
_REGION_FIELD = 3


def _region(arn: str) -> str:
    parts = arn.split(":")
    return parts[_REGION_FIELD] if len(parts) > _REGION_FIELD else ""


def next_steps(outputs: dict[str, dict[str, str]]) -> str:
    backend = outputs.get(BACKEND_STACK, {})
    store = outputs.get(DEMO_STORE_STACK, {})
    lines: list[str] = []

    if backend:
        topic = backend["AlarmTopicArn"]
        lines += [
            "Backend",
            f"  URL, for the plugin's connection page:  {backend['ApiUrl']}",
            "  Be told when something fails (confirm the email AWS sends you):",
            f"    aws sns subscribe --region {_region(topic)} --topic-arn {topic} \\",
            "      --protocol email --notification-endpoint <your address>",
            "",
        ]
    if store:
        secret = store["AdminPasswordSecretArn"]
        lines += [
            "Demo store",
            f"  Store:     {store['StoreUrl']}",
            f"  Admin:     {store['AdminUrl']}   user: admin",
            "  Password:",
            f"    aws secretsmanager get-secret-value --region {_region(secret)} \\",
            f"      --secret-id {secret} --query SecretString --output text",
            "",
        ]
    if backend:
        region = _region(backend["AlarmTopicArn"])
        where = "the demo store" if store else "a store"
        lines += [
            f"To take payments, connect {where} to the backend (docs/deployment.md):",
            "  1. Issue an onboarding code. It is shown once and works for one connect:",
            f"       cd backend && AWS_DEFAULT_REGION={region} uv run python \\",
            f"         scripts/issue_onboarding_code.py --table {backend['TableName']}",
            "  2. In the store's admin, WooCommerce > Cobro Inmediato: enter the backend URL",
            "     and the code, save the webhook URL the page shows in Pey's portal, then",
            "     enter your Pey API key and the webhook secret Pey reveals, and connect.",
            "",
        ]
    if not lines:
        return "No stack of this app is in the outputs file.\n"
    return "\n".join(lines)


def main(arguments: list[str]) -> int:
    if len(arguments) != 1:
        print("usage: next_steps.py <outputs file of cdk deploy>", file=sys.stderr)
        return 2
    try:
        outputs = json.loads(Path(arguments[0]).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"Could not read the outputs of the deployment: {error}", file=sys.stderr)
        return 1
    print()
    print(next_steps(outputs), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
