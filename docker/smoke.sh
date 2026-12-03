#!/usr/bin/env bash
# Checks that the store started by `make up` is the one we expect: WordPress in es_MX,
# WooCommerce in MXN, the three sample products, the plugin active, pages served over HTTP
# and outgoing mail landing in Mailpit. Run it with `make smoke`.
set -euo pipefail

cd "$(dirname "$0")"
compose=(docker compose --progress quiet -f compose.yml)

failures=0
ok() { echo "ok   - $1"; }
fail() {
  echo "FAIL - $1"
  failures=$((failures + 1))
}

# check <description> <actual> <expected>
check() {
  if [ "$2" = "$3" ]; then
    ok "$1"
  else
    fail "$1 (expected '$3', got '$2')"
  fi
}

# check_contains <description> <haystack> <needle>
check_contains() {
  if [[ "$2" == *"$3"* ]]; then
    ok "$1"
  else
    fail "$1 (did not find '$3')"
  fi
}

wp() { "${compose[@]}" run --rm -T wpcli wp "$@"; }

site_url="$(wp option get siteurl)"
mailpit_url="http://$("${compose[@]}" port mailpit 8025)"
echo "Store: ${site_url}   Mailpit: ${mailpit_url}"

# --- Configuration -----------------------------------------------------------

check "WordPress locale is es_MX" "$(wp eval 'echo get_locale();')" "es_MX"
check "currency is MXN" "$(wp option get woocommerce_currency)" "MXN"
check "store country is Mexico" "$(wp option get woocommerce_default_country)" "MX:DF"
check "store is not in coming-soon mode" "$(wp option get woocommerce_coming_soon)" "no"
check "WooCommerce is active" "$(wp plugin get woocommerce --field=status)" "active"
check "Cobro Inmediato is active" "$(wp plugin get cobro-inmediato --field=status)" "active"

# --- Sample products ---------------------------------------------------------

# shellcheck disable=SC2016 # PHP code: the $variables are meant for PHP, not for the shell.
products="$(wp eval '
foreach ( array( "demo-1", "demo-50", "demo-500" ) as $sku ) {
	$product = wc_get_product( wc_get_product_id_by_sku( $sku ) );
	echo $sku, "=", $product ? $product->get_price() . ":" . $product->get_status() : "missing", " ";
}')"
check "sample products exist at \$1, \$50 and \$500" "$products" \
  "demo-1=1:publish demo-50=50:publish demo-500=500:publish "
check "there are exactly three products" \
  "$(wp eval 'echo count( wc_get_products( array( "limit" => -1, "return" => "ids" ) ) );')" "3"

# --- HTTP --------------------------------------------------------------------

catalogue="$(curl -fsSL "${site_url}/?post_type=product" || true)"
check_contains "storefront is in Spanish" "$catalogue" "Añadir al carrito"
check_contains "catalogue lists the \$1 product" "$catalogue" "Donativo simbólico"
check_contains "catalogue lists the \$500 product" "$catalogue" "Curso en línea"
check "REST API answers on pretty permalinks" \
  "$(curl -sS -o /dev/null -w '%{http_code}' "${site_url}/wp-json/")" "200"
check "checkout page exists" \
  "$(wp eval 'echo get_post_status( wc_get_page_id( "checkout" ) );')" "publish"

# --- Mail --------------------------------------------------------------------

subject="cobro-smoke-$(date +%s)"
check "WordPress accepts an outgoing email" \
  "$(wp eval "var_export( wp_mail( 'buyer@cobro-inmediato.test', '${subject}', 'Smoke test.' ) );")" "true"
check_contains "the email arrives in Mailpit" \
  "$(curl -fsS "${mailpit_url}/api/v1/messages" || true)" "$subject"

echo
if [ "$failures" -gt 0 ]; then
  echo "${failures} check(s) failed."
  exit 1
fi
echo "All checks passed."
