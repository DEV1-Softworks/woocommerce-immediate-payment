#!/usr/bin/env bash
# Sets up the demo store on its EC2 instance (Amazon Linux 2023) and brings it to the
# release that was just unpacked next to this script. Systems Manager runs it as root (the
# association in DemoStoreStack): on the first deployment, and again whenever a deployment
# changes the plugin, these files or the store's address. Idempotent.
#
#   COBRO_RELEASE_DIR      where the release was unpacked: store/, wordpress/, plugin/
#   COBRO_SITE_URL         the store's public address (its CloudFront distribution)
#   COBRO_ADMIN_SECRET_ID  the Secrets Manager secret holding the administrator's password
#
# What it prints is kept by Systems Manager (the start of it) and in the log below (all
# of it): it says what it does and never prints a secret.
set -euo pipefail
umask 022

: "${COBRO_RELEASE_DIR:?COBRO_RELEASE_DIR is required}"
: "${COBRO_SITE_URL:?COBRO_SITE_URL is required}"
: "${COBRO_ADMIN_SECRET_ID:?COBRO_ADMIN_SECRET_ID is required}"

ROOT=/opt/cobro-inmediato
# The settings Docker Compose reads: the database password, made here once and kept only
# here, the store's address and the release in use.
SETTINGS="$ROOT/env"
LOG=/var/log/cobro-inmediato-provision.log

# Amazon Linux packages Docker but not Compose: the plugin comes from its GitHub release,
# pinned and checked against the checksum published with it.
COMPOSE_VERSION=5.8.1
compose_checksum() {
  case "$1" in
    aarch64) echo e169103deb35aa6633a78eca0a2a0658275d573dd689a33c839c71badfa00cce ;;
    x86_64) echo cf2713394ca63900da5d00e0be12045634cea93a504e1ab2f2ae24eed7f2d359 ;;
    *) return 1 ;;
  esac
}

step() { printf '\n==> %s\n' "$*"; }

compose() {
  docker compose --progress quiet --env-file "$SETTINGS" -f "$COBRO_RELEASE_DIR/store/compose.yml" "$@"
}

case "$COBRO_RELEASE_DIR" in
  "$ROOT"/releases/?*) ;;
  *)
    echo "COBRO_RELEASE_DIR must be a directory under $ROOT/releases." >&2
    exit 2
    ;;
esac
for part in store/compose.yml store/cobro-store wordpress/bootstrap.sh plugin/cobro-inmediato.php; do
  if [ ! -f "$COBRO_RELEASE_DIR/$part" ]; then
    echo "The release is incomplete: $COBRO_RELEASE_DIR/$part is missing." >&2
    exit 2
  fi
done

exec > >(tee -a "$LOG") 2>&1
echo "--- $(date --utc +%Y-%m-%dT%H:%M:%SZ) release $(basename "$COBRO_RELEASE_DIR")"

# --- The instance ------------------------------------------------------------

# The instance has 2 GB of memory. Swap keeps a burst (installing WooCommerce, an update)
# from ending with the kernel killing the database.
if ! grep -q '^/swapfile ' /proc/swaps; then
  step "Adding 2 GB of swap"
  if [ ! -f /swapfile ]; then
    dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null
  fi
  swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab
fi

if ! command -v docker >/dev/null; then
  step "Installing Docker"
  # The list of packages goes nowhere: Systems Manager keeps only the start of the output.
  dnf install --assumeyes --quiet docker >/dev/null
fi

if [ "$(docker compose version --short 2>/dev/null || true)" != "$COMPOSE_VERSION" ]; then
  step "Installing Docker Compose ${COMPOSE_VERSION}"
  architecture="$(uname -m)"
  if ! checksum="$(compose_checksum "$architecture")"; then
    echo "No Docker Compose checksum is pinned for ${architecture}." >&2
    exit 1
  fi
  plugin_dir=/usr/local/lib/docker/cli-plugins
  mkdir -p "$plugin_dir"
  curl --fail --silent --show-error --location --retry 3 --output "$plugin_dir/docker-compose.download" \
    "https://github.com/docker/compose/releases/download/v${COMPOSE_VERSION}/docker-compose-linux-${architecture}"
  echo "${checksum}  ${plugin_dir}/docker-compose.download" | sha256sum --check --quiet
  install --mode 0755 "$plugin_dir/docker-compose.download" "$plugin_dir/docker-compose"
  rm -f "$plugin_dir/docker-compose.download"
fi

systemctl enable --now --quiet docker

# --- Settings ----------------------------------------------------------------

database_password=""
if [ -f "$SETTINGS" ]; then
  database_password="$(sed -n 's/^COBRO_DB_PASSWORD=//p' "$SETTINGS")"
fi
if [ -z "$database_password" ]; then
  database_password="$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
fi
(
  umask 077
  {
    printf 'COBRO_DB_PASSWORD=%s\n' "$database_password"
    printf 'COBRO_SITE_URL=%s\n' "$COBRO_SITE_URL"
    printf 'COBRO_RELEASE_DIR=%s\n' "$COBRO_RELEASE_DIR"
  } >"$SETTINGS.new"
)
mv "$SETTINGS.new" "$SETTINGS"
unset database_password

# `sudo cobro-store ps`, `sudo cobro-store wp plugin list`: Compose with these settings.
install --mode 0755 "$COBRO_RELEASE_DIR/store/cobro-store" /usr/local/bin/cobro-store

# --- The store ---------------------------------------------------------------

step "Starting the store"
compose --profile tools pull
# A new release has new paths, so this replaces the containers that mount the plugin.
compose up --detach --wait --remove-orphans

if compose run --rm -T wpcli wp core is-installed 2>/dev/null; then
  step "Updating the store's setup"
  compose run --rm -T wpcli
else
  step "Installing WordPress and WooCommerce"
  # The password goes from Secrets Manager to the one-off container's environment and is
  # never written to the instance's disk outside WordPress's own (hashed) user record.
  admin_password="$(aws secretsmanager get-secret-value --secret-id "$COBRO_ADMIN_SECRET_ID" \
    --query SecretString --output text)"
  if [ -z "$admin_password" ]; then
    echo "The administrator's password could not be read from Secrets Manager." >&2
    exit 1
  fi
  COBRO_ADMIN_PASSWORD="$admin_password" compose run --rm -T wpcli
  unset admin_password
fi

# The store is only reachable through CloudFront, so this also proves that CloudFront
# reaches the instance: the distribution, the security group and WordPress's address.
step "Checking that the store answers at ${COBRO_SITE_URL}"
answered=false
for _ in $(seq 1 30); do
  if curl --fail --silent --show-error --output /dev/null --max-time 20 "${COBRO_SITE_URL}/wp-json/"; then
    answered=true
    break
  fi
  sleep 10
done
if [ "$answered" != true ]; then
  echo "The store did not answer at ${COBRO_SITE_URL}/wp-json/ within five minutes." >&2
  echo "On the instance: sudo cobro-store ps; sudo cobro-store logs wordpress; less ${LOG}" >&2
  exit 1
fi
echo "The store answers."

# Releases other than this one are no longer mounted anywhere.
find "$ROOT/releases" -mindepth 1 -maxdepth 1 -type d ! -path "$COBRO_RELEASE_DIR" -exec rm -rf {} +
docker image prune --force >/dev/null

step "Done"
