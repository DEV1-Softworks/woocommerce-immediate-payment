#!/usr/bin/env bash
# The rehearsal of the demo store's provisioning. Runs inside an amazonlinux:2023 container
# started by `make rehearse-demo-store` (privileged, because it runs Docker inside), with
# what `render.py` built mounted at /rehearsal.
#
# It does what Systems Manager does on the instance: runs the association's commands, as
# root. Twice with one release, then with a second one. The AWS CLI, systemd and swap are
# stand-ins (shims/); Docker, Docker Compose, the images, WordPress and WooCommerce are
# real. It proves the commands and provision.sh, not the AWS resources around them.
set -euo pipefail

SECRET="rehearsal-admin-password-0123456789"
WORDPRESS="cobro-inmediato-demo-wordpress-1"
DATABASE="cobro-inmediato-demo-db-1"
PLUGIN_PATH="/var/www/html/wp-content/plugins/cobro-inmediato"
SECOND_RELEASE="2222222222222222"

failures=0
# check <what is expected> <command...>: the command must succeed.
check() {
  local expected="$1"
  shift
  if "$@" >/dev/null 2>&1; then
    printf '  ok      %s\n' "$expected"
  else
    printf '  FAILED  %s\n' "$expected"
    failures=$((failures + 1))
  fi
}
container_id() { docker inspect --format '{{.Id}}' "$1"; }
wp() { cobro-store wp "$@" 2>/dev/null; }
same() { [ "$1" = "$2" ]; }
different() { [ "$1" != "$2" ]; }

# What the instance's image has and the container's lacks.
dnf install --assumeyes --quiet python3 procps-ng findutils grep >/dev/null
install --mode 0755 /rehearsal/shims/* /usr/local/sbin/
export PATH="/usr/local/sbin:$PATH"

printf '\n##### A new instance\n'
sh /rehearsal/commands.sh

first_release="$(sed -n 's/^COBRO_RELEASE_DIR=//p' /opt/cobro-inmediato/env)"
check "WooCommerce is active" wp plugin is-active woocommerce
check "the plugin is active" wp plugin is-active cobro-inmediato
check "the store knows its address" same "$(wp option get home)" "http://localhost"
check "WordPress runs as a production site" same "$(wp eval 'echo wp_get_environment_type();')" "production"
check "the store answers its visitors" curl --fail --silent --output /dev/null http://localhost/
check "another Host header does not move the store" \
  grep -q 'http://localhost/' <(curl --silent --header 'Host: elsewhere.example' http://localhost/)
check "the administrator's password is the secret's" wp user check-password admin "$SECRET"
check "the password is in no log" \
  same "$(grep -c "$SECRET" /var/log/cobro-inmediato-provision.log /var/log/dockerd.log | tr '\n' ' ')" \
  "/var/log/cobro-inmediato-provision.log:0 /var/log/dockerd.log:0 "
check "the settings are root's alone" same "$(stat --format '%a %U' /opt/cobro-inmediato/env)" "600 root"
check "the plugin's code is read-only in the container" \
  different "$(docker exec "$WORDPRESS" sh -c "touch $PLUGIN_PATH/x 2>/dev/null && echo written")" "written"
check "Mailpit listens on the instance only" \
  grep -q '127.0.0.1:8025->8025' <(docker ps --format '{{.Ports}}' --filter name=mailpit)

order="$(wp eval 'echo wc_create_order()->get_id();')"
wordpress_before="$(container_id "$WORDPRESS")"
database_before="$(container_id "$DATABASE")"

printf '\n##### The same release again\n'
sh /rehearsal/commands.sh
check "nothing was restarted" same "$(container_id "$WORDPRESS")" "$wordpress_before"

printf '\n##### A second release\n'
sh /rehearsal/commands-2.sh
check "WordPress runs from the new release" different "$(container_id "$WORDPRESS")" "$wordpress_before"
check "the new plugin file is there" docker exec "$WORDPRESS" test -f "$PLUGIN_PATH/second-release.txt"
check "the database was left alone" same "$(container_id "$DATABASE")" "$database_before"
check "the order is still there" same "$(wp eval "echo wc_get_order( $order ) ? 'kept' : 'lost';")" "kept"
check "the administrator's password is unchanged" wp user check-password admin "$SECRET"
check "the old release is gone" same "$(ls /opt/cobro-inmediato/releases)" "$SECOND_RELEASE"
check "the store answers its visitors" curl --fail --silent --output /dev/null http://localhost/

printf '\n##### Releases that must be refused\n'
provision="/opt/cobro-inmediato/releases/$SECOND_RELEASE/store/provision.sh"
refuses() {
  ! COBRO_RELEASE_DIR="$1" COBRO_SITE_URL=http://localhost COBRO_ADMIN_SECRET_ID=none bash "$provision"
}
mkdir -p /opt/cobro-inmediato/releases/incomplete/store
check "a release with files missing" refuses /opt/cobro-inmediato/releases/incomplete
check "a release kept somewhere else" refuses "/tmp/${first_release##*/}"

echo
if [ "$failures" -gt 0 ]; then
  echo "The rehearsal failed: $failures check(s)."
  exit 1
fi
echo "The rehearsal passed."
