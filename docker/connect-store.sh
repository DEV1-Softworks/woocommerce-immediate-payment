#!/usr/bin/env bash
# Connects the local store to the local backend, unless it is connected already: an
# onboarding code from the operator's CLI, then `wp cobro-inmediato connect`, the same
# two steps a real store takes. Run by `make up`, and by hand with `make connect-store`.
#
# Only against the fake Pey. With the real one, connecting takes the merchant's own Pey
# API key and webhook secret, which belong in the plugin's settings, not in a script.
set -euo pipefail

cd "$(dirname "$0")"
compose=(docker compose --progress quiet -f compose.yml)
wp() { "${compose[@]}" run --rm -T wpcli wp "$@"; }

if [ "$("${compose[@]}" exec -T backend printenv PEY_MODE || true)" != "fake" ]; then
  echo "The backend talks to the real Pey: connect the store from the plugin's settings."
  exit 0
fi

if status="$(wp cobro-inmediato status 2>/dev/null)"; then
  echo "$status"
  exit 0
fi

code="$("${compose[@]}" exec -T backend python scripts/issue_onboarding_code.py |
  sed -n 's/^Onboarding code: *//p')"
if [ -z "$code" ]; then
  echo "The backend issued no onboarding code." >&2
  exit 1
fi

# The fake Pey takes any API key, and the webhook secret signs the webhooks of simulated
# payments (`make simulate-payment`). Both are made up here, go through stdin and are kept
# only by the backend, encrypted.
api_key="local-$(head -c 18 /dev/urandom | base64 | tr -d '+/=')"
webhook_secret="whsec_$(head -c 24 /dev/urandom | base64)"
# The backend reaches the store by its name on the Compose network, not by localhost.
printf '%s\n%s\n' "$api_key" "$webhook_secret" |
  wp cobro-inmediato connect --backend-url=http://backend:8787 --site-url=http://wordpress --code="$code"
