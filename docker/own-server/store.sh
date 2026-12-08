#!/usr/bin/env bash
# The demo store on a server of your own, next to a site that already owns ports 80 and
# 443 and whose reverse proxy ends HTTPS (docs/deployment.md, "The demo store on a server
# of your own"). It runs the containers of the demo store in AWS
# (infra/demo_store/compose.yml) without AWS: no CloudFront, no Secrets Manager and no
# Systems Manager. The backend still runs in AWS; the store is connected to it by hand.
#
#   COBRO_SITE_URL=https://tienda.example.com bash docker/own-server/store.sh up
#   bash docker/own-server/store.sh ps
#   bash docker/own-server/store.sh logs --tail 100 wordpress
#   bash docker/own-server/store.sh wp plugin list
#
# `up` starts the store, or brings it to the code of this checkout; it is idempotent and
# prints no secret except, once, the password of a new store's administrator. Anything
# else is handed to Docker Compose with the store's settings.
#
# Run it as a user who may use Docker, always the same one: the settings and the copy of
# the code in use live in that user's COBRO_STORE_HOME (~/cobro-store), outside the
# checkout.
#
#   COBRO_SITE_URL       the store's public address, https://... Needed the first time
#   COBRO_PROXY_NETWORK  the Docker network the proxy is on (shared-host)
#   COBRO_PROXY_ALIAS    the store's name on that network (cobro-store)
#   COBRO_HTTP_PORT      where the server itself reaches the store (127.0.0.1:8081)
set -euo pipefail
umask 022

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
STORE_HOME="${COBRO_STORE_HOME:-$HOME/cobro-store}"
SETTINGS="$STORE_HOME/env"

step() { printf '\n==> %s\n' "$*"; }

fail() {
  echo "store.sh: $*" >&2
  exit 1
}

# The value of a setting saved by an earlier `up`, or nothing.
setting() {
  if [ -r "$SETTINGS" ]; then
    sed -n "s/^$1=//p" "$SETTINGS"
  fi
}

# Docker Compose with the release in use and its settings.
compose() {
  local release
  release="$(setting COBRO_RELEASE_DIR)"
  if [ -z "$release" ] || [ ! -f "$release/store/compose.yml" ]; then
    fail "there is no store here yet. Start it with: COBRO_SITE_URL=https://... bash docker/own-server/store.sh up"
  fi
  docker compose --env-file "$SETTINGS" \
    -f "$release/store/compose.yml" -f "$release/store/own-server.yml" "$@"
}

up() {
  command -v docker >/dev/null || fail "Docker is not installed."
  docker compose version >/dev/null 2>&1 || fail "the Docker Compose plugin is not installed."
  command -v curl >/dev/null || fail "curl is not installed."

  local site_url network proxy_alias port database_password staging digest release host answered
  site_url="${COBRO_SITE_URL:-$(setting COBRO_SITE_URL)}"
  site_url="${site_url%/}"
  network="${COBRO_PROXY_NETWORK:-$(setting COBRO_PROXY_NETWORK)}"
  network="${network:-shared-host}"
  proxy_alias="${COBRO_PROXY_ALIAS:-$(setting COBRO_PROXY_ALIAS)}"
  proxy_alias="${proxy_alias:-cobro-store}"
  port="${COBRO_HTTP_PORT:-$(setting COBRO_HTTP_PORT)}"
  port="${port:-127.0.0.1:8081}"

  if [ -z "$site_url" ]; then
    fail "set COBRO_SITE_URL the first time, for example COBRO_SITE_URL=https://tienda.example.com"
  fi
  # The proxy in front ends HTTPS, and WordPress is told its visitors are on https
  # whatever the request says: an http address would never match what they see.
  case "$site_url" in
    https://*/* | https://*[!A-Za-z0-9.:-]*) fail "COBRO_SITE_URL must be https://, a host name and nothing after it." ;;
    https://?*) ;;
    *) fail "COBRO_SITE_URL must start with https://: the proxy in front of the store ends HTTPS." ;;
  esac
  # Ports 80 and 443 of the server belong to the other site.
  case "$port" in
    127.0.0.1:?*) ;;
    *) fail "COBRO_HTTP_PORT must be 127.0.0.1:<port>: the store is reached through the proxy, not directly." ;;
  esac

  # --- Settings --------------------------------------------------------------

  # The database password is made here once and kept only here.
  database_password="$(setting COBRO_DB_PASSWORD)"
  if [ -z "$database_password" ]; then
    database_password="$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  fi

  # --- The release -----------------------------------------------------------

  # A copy of what the containers mount, so that the checkout can change (git pull)
  # without changing a running store. The copy is named after its content: the same code
  # gives the same paths and nothing restarts, and new code gives new paths, which is
  # what makes Docker Compose replace the containers that mount the plugin.
  step "Copying the plugin and the store's files"
  staging="$STORE_HOME/releases/.staging"
  rm -rf "$staging"
  mkdir -p "$staging/store"
  # The installable plugin, as `make plugin-dist` builds it.
  tar -C "$REPO/plugin" --exclude-from="$REPO/plugin/cobro-inmediato/.distignore" -cf - cobro-inmediato |
    tar -C "$staging" -xf -
  mv "$staging/cobro-inmediato" "$staging/plugin"
  cp -R "$REPO/docker/wordpress" "$staging/wordpress"
  cp "$REPO/infra/demo_store/compose.yml" "$staging/store/compose.yml"
  cp "$REPO/docker/own-server/compose.yml" "$staging/store/own-server.yml"
  digest="$(cd "$staging" && find . -type f -exec sha256sum {} + | LC_ALL=C sort -k 2 | sha256sum | cut -c 1-16)"
  release="$STORE_HOME/releases/$digest"
  if [ -d "$release" ]; then
    rm -rf "$staging"
    echo "The store already has this code."
  else
    mv "$staging" "$release"
  fi

  (
    umask 077
    {
      printf 'COBRO_DB_PASSWORD=%s\n' "$database_password"
      printf 'COBRO_SITE_URL=%s\n' "$site_url"
      printf 'COBRO_RELEASE_DIR=%s\n' "$release"
      printf 'COBRO_HTTP_PORT=%s\n' "$port"
      printf 'COBRO_PROXY_NETWORK=%s\n' "$network"
      printf 'COBRO_PROXY_ALIAS=%s\n' "$proxy_alias"
    } >"$SETTINGS.new"
  )
  mv "$SETTINGS.new" "$SETTINGS"
  unset database_password

  # --- The store -------------------------------------------------------------

  # The proxy's project normally creates the network. Creating it here lets the store
  # start first; whichever comes second finds it.
  if ! docker network inspect "$network" >/dev/null 2>&1; then
    step "Creating the Docker network ${network}"
    docker network create "$network" >/dev/null
  fi

  step "Starting the store"
  compose --progress quiet --profile tools pull
  compose --progress quiet up --detach --wait --remove-orphans

  step "Installing or updating WordPress and WooCommerce"
  compose --progress quiet run --rm -T wpcli

  # Asked on the server itself, with the Host header a visitor's request carries. The
  # proxy and the certificate are the other site's, and are not checked here.
  host="${site_url#https://}"
  step "Checking that the store answers for ${host}"
  answered=false
  for _ in $(seq 1 30); do
    if curl --fail --silent --show-error --output /dev/null --max-time 20 \
      --header "Host: ${host}" "http://${port}/wp-json/"; then
      answered=true
      break
    fi
    sleep 5
  done
  if [ "$answered" != true ]; then
    echo "The store did not answer at http://${port}/wp-json/ for ${host}." >&2
    echo "Look at: bash docker/own-server/store.sh ps; bash docker/own-server/store.sh logs wordpress" >&2
    exit 1
  fi
  echo "The store answers."

  # Releases other than this one are no longer mounted anywhere.
  find "$STORE_HOME/releases" -mindepth 1 -maxdepth 1 -type d ! -path "$release" -exec rm -rf {} +

  step "Done"
  echo "The proxy on this server must send ${host} to ${proxy_alias}:80 on the Docker network ${network}."
  echo "Then open ${site_url}/wp-admin and connect the store (docs/deployment.md)."
}

case "${1:-}" in
  up)
    shift
    [ "$#" -eq 0 ] || fail "up takes no arguments; the settings are environment variables."
    up
    ;;
  "" | help | -h | --help)
    # The comment at the top of this file.
    awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "${BASH_SOURCE[0]}"
    ;;
  wp)
    shift
    compose run --rm wpcli wp "$@"
    ;;
  *)
    compose "$@"
    ;;
esac
