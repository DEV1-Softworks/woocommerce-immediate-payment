#!/usr/bin/env bash
# Installs and configures a store: WordPress, WooCommerce (es_MX, MXN), three sample
# products and the Cobro Inmediato plugin. Runs inside the wpcli container of the local
# store (see compose.yml) and of the demo store in AWS (infra/demo_store/compose.yml), and
# is idempotent: running it again changes nothing and prints no credentials.
set -euo pipefail

: "${COBRO_SITE_URL:?COBRO_SITE_URL is required}"
ADMIN_USER="${COBRO_ADMIN_USER:-admin}"
ADMIN_EMAIL="admin@cobro-inmediato.test"
WOOCOMMERCE_VERSION="${COBRO_WOOCOMMERCE_VERSION:?COBRO_WOOCOMMERCE_VERSION is required}"
LOCALE="es_MX"

step() { printf '\n==> %s\n' "$*"; }

set_option() { wp option update "$1" "$2" --quiet; }

# Runs a command with stderr held back, and shows it only if the command fails.
quiet_unless_failed() {
  local errors
  errors="$(mktemp)"
  if ! "$@" 2>"$errors"; then
    cat "$errors" >&2
    return 1
  fi
}

# create_product <sku> <price> <name> <short description>
create_product() {
  local sku="$1" price="$2" name="$3" description="$4"
  if [ "$(wp eval "echo wc_get_product_id_by_sku( '${sku}' );")" != "0" ]; then
    echo "Product ${sku} already exists."
    return
  fi
  wp wc product create --user="$ADMIN_USER" --porcelain \
    --sku="$sku" --name="$name" --short_description="$description" \
    --type=simple --status=publish --regular_price="$price" \
    --virtual=true --manage_stock=true --stock_quantity=100 >/dev/null
  echo "Created product ${sku} (\$${price} MXN)."
}

if [ ! -f wp-config.php ]; then
  echo "wp-config.php is missing: the wordpress container has not finished starting." >&2
  exit 1
fi

# --- WordPress ---------------------------------------------------------------

fresh_install=false
password_source=""
if ! wp core is-installed 2>/dev/null; then
  step "Installing WordPress"
  fresh_install=true
  if [ -n "${COBRO_ADMIN_PASSWORD:-}" ]; then
    admin_password="$COBRO_ADMIN_PASSWORD"
    password_source="provided"
  else
    admin_password="$(php -r 'echo bin2hex( random_bytes( 12 ) );')"
    password_source="generated"
  fi
  # The password goes through stdin so it never shows up in the process list.
  printf '%s\n' "$admin_password" | wp core install \
    --url="$COBRO_SITE_URL" --title="Cobro Inmediato (demo)" \
    --admin_user="$ADMIN_USER" --admin_email="$ADMIN_EMAIL" \
    --skip-email --prompt=admin_password >/dev/null
  echo "WordPress installed at ${COBRO_SITE_URL}."
fi

step "Configuring WordPress (${LOCALE}, America/Mexico_City)"
wp language core install "$LOCALE" --quiet
if [ "$(wp eval 'echo get_locale();')" != "$LOCALE" ]; then
  wp site switch-language "$LOCALE" --quiet
fi
set_option timezone_string "America/Mexico_City"
set_option blogdescription "Tienda de demostración"
# A demo store has no business in search results.
set_option blog_public 0
if [ "$(wp option get permalink_structure)" != "/%postname%/" ]; then
  wp rewrite structure '/%postname%/' --quiet
fi

# --- WooCommerce -------------------------------------------------------------

step "Setting up WooCommerce ${WOOCOMMERCE_VERSION}"
if ! wp plugin is-installed woocommerce; then
  wp plugin install woocommerce --version="$WOOCOMMERCE_VERSION" --quiet
fi
if ! wp plugin is-active woocommerce; then
  # With WP_DEBUG on, the first activation logs queries against tables that WooCommerce
  # creates a moment later. That noise is expected; real failures are still shown.
  quiet_unless_failed wp plugin activate woocommerce --quiet
fi
wp language plugin install woocommerce "$LOCALE" --quiet

step "Configuring the store (Mexico, MXN)"
set_option woocommerce_store_address "Av. Paseo de la Reforma 222"
set_option woocommerce_store_city "Ciudad de México"
set_option woocommerce_default_country "MX:DF"
set_option woocommerce_store_postcode "06600"
set_option woocommerce_currency "MXN"
set_option woocommerce_currency_pos "left"
set_option woocommerce_price_thousand_sep ","
set_option woocommerce_price_decimal_sep "."
set_option woocommerce_price_num_decimals 2
set_option woocommerce_calc_taxes "no"
set_option woocommerce_manage_stock "yes"
set_option woocommerce_enable_guest_checkout "yes"
set_option woocommerce_allow_tracking "no"
# New stores start hidden behind a "coming soon" page; this one must be open.
set_option woocommerce_coming_soon "no"
# Skip the setup wizard so /wp-admin opens on the dashboard.
wp option update woocommerce_onboarding_profile '{"skipped":true}' --format=json --quiet
wp transient delete _wc_activation_redirect --quiet 2>/dev/null || true
wp wc tool run install_pages --user="$ADMIN_USER" >/dev/null
wp rewrite flush --quiet

step "Setting up the sample products"
create_product "demo-1" "1" "Donativo simbólico" "Producto de demostración de \$1 MXN."
create_product "demo-50" "50" "Guía digital" "Producto de demostración de \$50 MXN."
create_product "demo-500" "500" "Curso en línea" "Producto de demostración de \$500 MXN."

# --- Cobro Inmediato ---------------------------------------------------------

step "Activating Cobro Inmediato"
if ! wp plugin is-active cobro-inmediato; then
  wp plugin activate cobro-inmediato --quiet
fi
echo "Plugin version $(wp plugin get cobro-inmediato --field=version) is active."
# Offered at checkout from the start. Settings changed later in wp-admin are left alone.
if ! wp option get woocommerce_cobro_inmediato_settings >/dev/null 2>&1; then
  wp option update woocommerce_cobro_inmediato_settings '{"enabled":"yes"}' --format=json --quiet
  echo "CoDi payments are enabled at checkout."
fi

# --- Summary -----------------------------------------------------------------

cat <<SUMMARY

============================================================
 Cobro Inmediato: ${COBRO_STORE_NAME:-the local store} is ready

   Store:    ${COBRO_SITE_URL}
   Admin:    ${COBRO_SITE_URL}/wp-admin
   Mailpit:  ${COBRO_MAILPIT_URL:-http://localhost:8025}
   User:     ${ADMIN_USER}
SUMMARY
if [ -n "${COBRO_ADMIN_PASSWORD_SOURCE:-}" ]; then
  # Whoever runs this script keeps the password somewhere else, and says where.
  echo "   Password: ${COBRO_ADMIN_PASSWORD_SOURCE}"
elif [ "$fresh_install" = true ] && [ "$password_source" = "generated" ]; then
  echo "   Password: ${admin_password}"
  echo
  echo " This password is shown only this once. Save it now."
elif [ "$fresh_install" = true ]; then
  echo "   Password: the value of COBRO_ADMIN_PASSWORD"
else
  echo
  echo " The admin password was shown on the first run. To set a new one:"
  echo "   make wp CMD=\"user update ${ADMIN_USER} --user_pass=<new password>\""
fi
echo "============================================================"
