#!/usr/bin/env bash
# Checks that the environment started by `make up` is the one we expect: WordPress in es_MX,
# WooCommerce in MXN, the three sample products, the plugin active, pages served over HTTP,
# outgoing mail landing in Mailpit, and the local backend up with its table, its KMS key and
# its queues, reachable from WordPress, and able to connect a store, tell its requests from
# forged ones, create a charge once however often it is asked, and take a webhook of Pey's
# once, refuse a forged one and work off what it queued. Last, the store's own plugin: it is
# connected, it offers CoDi at checkout, an order placed twice has one charge, the order's
# payment page and the routes its script asks answer only to the order key, a simulated
# payment is confirmed by the backend and marks the order as paid, the receiver of
# the backend's notifications takes only what is signed, the check of unpaid orders is on
# the scheduler, the connection page shows no secret and its actions do nothing for someone
# who may not manage the store, and the plugin speaks the store's language. Run it with
# `make smoke`.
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

# --- Backend -----------------------------------------------------------------

backend_url="http://$("${compose[@]}" port backend 8787)"
check "backend health endpoint answers"   "$(curl -sS "${backend_url}/v1/health" || true)" '{"status":"ok"}'
check "backend answers 404 for unknown routes, like API Gateway"   "$(curl -sS -o /dev/null -w '%{http_code}' "${backend_url}/v1/unknown")" "404"
check "backend table exists in DynamoDB Local"   "$("${compose[@]}" exec -T backend python -c '
import os, boto3
table = boto3.client("dynamodb").describe_table(TableName=os.environ["TABLE_NAME"])["Table"]
print(table["TableStatus"], len(table["GlobalSecondaryIndexes"]))')" "ACTIVE 1"
check "backend queues exist in the local SQS, each with its dead-letter queue" "$("${compose[@]}" exec -T backend python -c '
import os, boto3
prefix = os.environ["QUEUE_PREFIX"]
urls = boto3.client("sqs").list_queues(QueueNamePrefix=prefix)["QueueUrls"]
print(*sorted(url.rsplit("/", 1)[-1].removeprefix(prefix + "-") for url in urls))' || true)" \
  "confirmations confirmations-dead notifications notifications-dead"
# A throwaway value goes through the vault the handlers use: it must come back, sit in the
# table as ciphertext only, and refuse to decrypt for another store.
check "backend encrypts store credentials with the local KMS" "$("${compose[@]}" exec -T backend python -c '
import os, secrets, boto3
from cobro_inmediato.credentials import (
    CredentialKind, CredentialUnreadableError, credential_vault,
)
from cobro_inmediato.secret import Secret

kind, value = CredentialKind.PEY_API_KEY, secrets.token_urlsafe(24)
table, dynamodb = os.environ["TABLE_NAME"], boto3.client("dynamodb")
vault = credential_vault()
key = lambda store: {"pk": {"S": f"STORE#{store}"}, "sk": {"S": f"CREDENTIAL#{kind.value}"}}
try:
    vault.put("smoke_a", kind, Secret(value))
    item = dynamodb.get_item(TableName=table, Key=key("smoke_a"))["Item"]
    print("round-trip" if vault.get("smoke_a", kind).reveal() == value else "MISMATCH", end=" ")
    print("PLAINTEXT-STORED" if value in repr(item) else "ciphertext-only", end=" ")
    dynamodb.put_item(TableName=table, Item={**item, **key("smoke_b")})
    try:
        vault.get("smoke_b", kind)
        print("READABLE-BY-ANOTHER-STORE")
    except CredentialUnreadableError:
        print("bound-to-its-store")
finally:
    vault.delete("smoke_a", kind)
    vault.delete("smoke_b", kind)' || true)" "round-trip ciphertext-only bound-to-its-store"
# A throwaway store, from the operator's CLI to a signed request and back out of the table.
# Connecting asks Pey whether the API key is real, so this only runs against the fake Pey.
if [ "$("${compose[@]}" exec -T backend printenv PEY_MODE || true)" = "fake" ]; then
  check "backend connects a store, charges an order once and takes a Pey webhook once" \
    "$("${compose[@]}" exec -T backend sh -c \
      'python scripts/issue_onboarding_code.py | python -m local_adapter.store_check' || true)" \
    "connected signed-request-accepted replay-refused unsigned-refused swapped-body-refused code-works-once charge-created charge-not-duplicated webhook-accepted webhook-not-repeated forged-webhook-refused confirmation-worked-off ciphertext-only removed"
  # The store itself, connected by `make up`: its plugin signs, the backend's authorizer checks.
  check_contains "the store's plugin is connected to the backend" \
    "$(wp cobro-inmediato status 2>&1 || true)" "is active"
  check_contains "CoDi is offered as a payment method" \
    "$(wp eval 'echo implode( " ", array_keys( WC()->payment_gateways()->get_available_payment_gateways() ) );')" \
    "cobro_inmediato"
  # An order placed twice must have one charge, and the same order with another total none.
  # shellcheck disable=SC2016 # PHP code: the $variables are meant for PHP, not for the shell.
  check "placing an order asks for its charge once and sends the buyer to pay it" "$(wp eval '
$order = wc_create_order();
$order->add_product( wc_get_product( wc_get_product_id_by_sku( "demo-50" ) ), 1 );
$order->set_payment_method( "cobro_inmediato" );
$order->calculate_totals();
$gateway = WC()->payment_gateways()->payment_gateways()["cobro_inmediato"];
try {
	$first  = $gateway->process_payment( $order->get_id() );
	$charge = wc_get_order( $order->get_id() )->get_meta( "_cobro_inmediato_charge_id" );
	$gateway->process_payment( $order->get_id() );
	$order = wc_get_order( $order->get_id() );
	echo $first["redirect"] === $order->get_checkout_payment_url( true ) ? "to-pay-page " : "NO-PAY-PAGE ";
	echo "" !== $charge && $charge === $order->get_meta( "_cobro_inmediato_charge_id" ) ? "one-charge " : "CHARGE-CHANGED ";
	echo $order->get_meta( "_cobro_inmediato_charge_status" ), " ";
	$order->add_product( wc_get_product( wc_get_product_id_by_sku( "demo-1" ) ), 1 );
	$order->calculate_totals();
	try {
		$gateway->process_payment( $order->get_id() );
		echo "OTHER-TOTAL-ACCEPTED";
	} catch ( Exception $e ) {
		echo "other-total-refused";
	}
} catch ( Exception $e ) {
	echo "FAILED: ", $e->getMessage();
} finally {
	$order->delete( true );
}' || true)" "to-pay-page one-charge pending other-total-refused"
  # The order's payment page and the routes its script asks, over HTTP like a buyer's browser.
  # shellcheck disable=SC2016 # PHP code: the $variables are meant for PHP, not for the shell.
  read -r pay_id pay_key pay_url <<<"$(wp eval '
$order = wc_create_order();
$order->add_product( wc_get_product( wc_get_product_id_by_sku( "demo-50" ) ), 1 );
$order->set_payment_method( "cobro_inmediato" );
$order->calculate_totals();
$paying = WC()->payment_gateways()->payment_gateways()["cobro_inmediato"]->process_payment( $order->get_id() );
echo $order->get_id(), " ", $order->get_order_key(), " ", $paying["redirect"];' || true)"
  routes="${site_url}/wp-json/cobro-inmediato/v1/orders"
  page="$(curl -fsS "${pay_url:-${site_url}/missing}" || true)"
  check_contains "the payment page carries the frame its script draws in" "$page" 'id="cobro-inmediato-payment-app"'
  check_contains "the payment page loads its script" "$page" "cobro-inmediato/assets/js/payment-page.js"
  check_contains "the QR library comes from the plugin, not from a third party" \
    "$page" "cobro-inmediato/assets/lib/qrcode-generator/qrcode.js"
  check "a wrong order key learns nothing about the charge" \
    "$(curl -sS -o /dev/null -w '%{http_code}' "${routes}/${pay_id}/charge?key=wc_order_wrong")" "404"
  check "an order that does not exist gets the same answer" \
    "$(curl -sS -o /dev/null -w '%{http_code}' "${routes}/999999999/charge?key=${pay_key}")" "404"
  shown="$(curl -sS "${routes}/${pay_id}/charge?key=${pay_key}" || true)"
  check_contains "the order key shows the pending charge" "$shown" '"status":"pending","method":"qr"'
  check_contains "with the text of its QR" "$shown" '"qr_string":"'
  check "the browser is told neither the charge id nor the order key hash" \
    "$([[ "$shown" == *charge_id* || "$shown" == *order_key_hash* ]] && echo told || echo not-told)" "not-told"
  check_contains "choosing the phone sends the request and shows four digits of the number" \
    "$(curl -sS -X POST -H 'Content-Type: application/json' \
      -d "{\"key\":\"${pay_key}\",\"method\":\"push\",\"phone\":\"55 8765 4321\"}" \
      "${routes}/${pay_id}/method" || true)" '"push_sent":true,"phone_last4":"4321"'
  check "a payment link is refused while the merchant has not turned it on" \
    "$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
      -d "{\"key\":\"${pay_key}\",\"method\":\"link\"}" "${routes}/${pay_id}/method")" "400"
  # The buyer pays (the request sent to the phone, chosen just above) and Pey's webhook comes
  # twice. Everything after that is the backend's and the store's own doing.
  check_contains "a simulated payment is confirmed by the backend, its webhook delivered twice" \
    "$("${compose[@]}" exec -T backend python -m local_adapter.simulate_payment \
      --order "${pay_id:-0}" --webhooks 2 2>&1 || true)" "the charge is now: paid."
  paid_status=""
  for _ in 1 2 3 4 5 6 7 8; do
    paid_status="$(wp eval "echo wc_get_order( ${pay_id:-0} )->get_status();" || true)"
    if [ "$paid_status" = "processing" ]; then break; fi
    sleep 2
  done
  check "the store is notified and marks the order as paid" "$paid_status" "processing"
  wp eval "\$order = wc_get_order( ${pay_id:-0} ); \$order && \$order->delete( true );" || true
  # The receiver of the backend's notifications. Unsigned over HTTP, as anyone can send it;
  # then signed inside WordPress, so the store's secret never leaves it: one about an order
  # this store does not have, and the same one as if replayed an hour later.
  check "an unsigned notification is refused, whatever its body" \
    "$(curl -sS -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
      -d '{"type":' "${site_url}/?rest_route=/cobro-inmediato/v1/notify")" "401"
  # shellcheck disable=SC2016 # PHP code: the $variables are meant for PHP, not for the shell.
  check "a signed notification is taken, and a replayed one is not" "$(wp eval '
$key  = base64_decode( substr( \CobroInmediato\Connection::current()->notify_secret(), 6 ) );
$send = static function ( int $at ) use ( $key ): string {
	$charge  = "ch_" . str_repeat( "0", 32 );
	$body    = wp_json_encode( array( "type" => "charge.paid", "charge_id" => $charge, "order_id" => "999999999", "order_key_hash" => str_repeat( "0", 64 ) ) );
	$request = new WP_REST_Request( "POST", "/cobro-inmediato/v1/notify" );
	$request->set_body( $body );
	$request->set_header( "content-type", "application/json" );
	$request->set_header( "webhook-id", "$charge.paid" );
	$request->set_header( "webhook-timestamp", (string) $at );
	$request->set_header( "webhook-signature", "v1," . base64_encode( hash_hmac( "sha256", "$charge.paid.$at.$body", $key, true ) ) );
	$answer = rest_do_request( $request );
	return $answer->get_status() . ":" . ( $answer->get_data()["result"] ?? "?" );
};
echo $send( time() ), " ", $send( time() - 3600 );' || true)" "200:ignored 401:not_verified"
  check "the check of unpaid orders is on the scheduler, every five minutes" \
    "$(wp eval 'echo wp_get_schedule( "cobro_inmediato_reconcile" );' || true)" "cobro_inmediato_five_minutes"
  # The connection page, printed for an administrator: it names the store, says the backend
  # accepts it, and holds neither of the two secrets the store keeps.
  # shellcheck disable=SC2016 # PHP code: the $variables are meant for PHP, not for the shell.
  check "the connection page shows the store, its state and no secret" "$(wp eval '
wp_set_current_user( get_users( array( "role" => "administrator", "number" => 1, "fields" => "ID" ) )[0] );
ob_start();
\CobroInmediato\Admin\ConnectionPage::render();
$page   = ob_get_clean();
$stored = get_option( "cobro_inmediato_connection" );
echo (int) str_contains( $page, $stored["store_id"] ), ":", (int) str_contains( $page, "cobro-inmediato-status is-ok" ), ":",
	(int) str_contains( $page, substr( $stored["store_secret"], 6 ) ), ":", (int) str_contains( $page, substr( $stored["notify_secret"], 6 ) );' || true)" "1:1:0:0"
  # An action of that page, asked by nobody in particular and without its nonce. WordPress
  # ends the request, so the command fails, and the store must still be connected after it.
  wp eval '\CobroInmediato\Admin\ConnectionActions::disconnect();' >/dev/null 2>&1 || true
  check_contains "disconnecting without the capability and the nonce changes nothing" \
    "$(wp cobro-inmediato status 2>&1 || true)" "is active"
  check "the plugin speaks Mexican Spanish, to the buyer and to the merchant" \
    "$(wp eval 'echo __( "Pay with CoDi", "cobro-inmediato" ), " / ", __( "Connect this store", "cobro-inmediato" );' || true)" \
    "Paga con CoDi / Conectar esta tienda"
else
  echo "skip - connecting a store, placing an order and its payment page (PEY_MODE is not 'fake': it would ask the real Pey)"
fi
check "WordPress can reach the backend"   "$("${compose[@]}" exec -T wordpress curl -sS http://backend:8787/v1/health || true)"   '{"status":"ok"}'

echo
if [ "$failures" -gt 0 ]; then
  echo "${failures} check(s) failed."
  exit 1
fi
echo "All checks passed."
