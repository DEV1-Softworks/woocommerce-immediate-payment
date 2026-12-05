#!/usr/bin/env bash
# Points the local backend at the real Pey API or back at the fake one. Behind
# `make real-mode` and `make fake-mode`; docs/local-development.md has the whole story.
#
#   pey-mode.sh live    # api.pey.mx: charges created from here take real money
#   pey-mode.sh fake    # the in-process fake: nobody pays until `make simulate-payment`
#
# The choice is kept in docker/.env (gitignored) as COBRO_PEY_MODE, so it survives
# `make down` and `make up`. No Pey credential is read, written or asked for here: with the
# real Pey, the store is connected from its own admin pages, as a merchant connects it.
set -euo pipefail

cd "$(dirname "$0")"
compose=(docker compose --progress quiet -f compose.yml)
wp() { "${compose[@]}" run --rm -T wpcli wp "$@"; }

mode="${1:-}"
case "$mode" in
live | fake) ;;
*)
  echo "Usage: $0 live|fake" >&2
  exit 2
  ;;
esac

current="$("${compose[@]}" exec -T backend printenv PEY_MODE 2>/dev/null || true)"
if [ -z "$current" ]; then
  echo "The local backend is not running. Start it first: make up" >&2
  exit 1
fi

real_mode_steps() {
  cat <<'STEPS'

The local backend talks to the REAL Pey (api.pey.mx). Whatever is paid from here is paid
with real money, and Pey cannot cancel or refund a charge. Use the $1 product.

The store is not connected. To connect it with your own Pey account:

  1. Let Pey reach the backend: open a tunnel to http://localhost:8787 and note its
     https address (for example: cloudflared tunnel --url http://localhost:8787).
  2. Issue an onboarding code:   make onboarding-code
  3. In the store's admin (WooCommerce > Cobro Inmediato) enter that https address as the
     backend address and the code. Save the webhook URL the page shows in Pey's portal,
     then enter your Pey API key and the webhook secret Pey reveals. Under "Advanced",
     set the store's address to http://wordpress, and connect.
  4. Buy the $1 product at http://localhost:8080 and pay it from your banking app.

Back to the fake Pey:   make fake-mode
STEPS
}

if [ "$current" = "$mode" ]; then
  echo "The local backend already uses the ${mode} Pey."
  if [ "$mode" = "live" ]; then real_mode_steps; fi
  exit 0
fi

# A charge belongs to the Pey it was created at. The other one has never heard of its QR:
# asked about it, it says "not paid", and a charge that was paid would be left to expire.
open="$("${compose[@]}" exec -T backend python -c '
from cobro_inmediato.charges import charge_book
print(len(charge_book().open_charge_ids(limit=100)))')"
if [ "$open" != "0" ]; then
  echo "${open} charge(s) are still open, created at the ${current} Pey, and the ${mode} one" >&2
  echo "knows nothing of them. Wait until they are paid or expire (seven minutes at most)" >&2
  echo "and try again, or start from scratch with: make reset" >&2
  exit 1
fi

if [ "$mode" = "live" ]; then
  # The store was connected with a made-up API key, which must never be sent to Pey.
  # Disconnected, the store offers no CoDi payment until it is connected again by hand.
  wp cobro-inmediato disconnect --yes >/dev/null 2>&1 || true
fi

# Compose reads docker/.env on its own. Every other line of it is left as it was.
touch .env
kept="$(grep -v '^COBRO_PEY_MODE=' .env || true)"
{
  if [ -n "$kept" ]; then printf '%s\n' "$kept"; fi
  if [ "$mode" = "live" ]; then echo "COBRO_PEY_MODE=live"; fi
} >.env.tmp
mv .env.tmp .env
# Nothing left to say: no file is the same as an empty one.
if [ ! -s .env ]; then rm -f .env; fi

# The environment changed, so this replaces the backend's container and waits for it.
"${compose[@]}" up --detach --wait backend

now="$("${compose[@]}" exec -T backend printenv PEY_MODE || true)"
if [ "$now" != "$mode" ]; then
  echo "The backend still says PEY_MODE=${now}. Is COBRO_PEY_MODE set in your shell?" >&2
  exit 1
fi

if [ "$mode" = "live" ]; then
  real_mode_steps
else
  echo "The local backend uses the fake Pey again: no real money moves."
  bash connect-store.sh
fi
