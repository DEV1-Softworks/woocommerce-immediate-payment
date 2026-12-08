=== Cobro Inmediato for WooCommerce ===
Contributors: dev1softworks
Tags: woocommerce, payments, codi, qr, mexico
Requires at least: 6.5
Tested up to: 7.2
Requires PHP: 8.2
Stable tag: 0.1.0
License: GPL-2.0-or-later
License URI: https://www.gnu.org/licenses/gpl-2.0.html

Instant CoDi payments for WooCommerce, powered by the Pey API. Not affiliated with Pey or Banco de México.

== Description ==

Cobro Inmediato lets a WooCommerce store in Mexico charge with CoDi. The buyer pays from their banking app by scanning a QR code, accepting a push notification on their phone, or opening a payment link, and the order is marked as paid as soon as the payment is confirmed.

This plugin is an independent project. It is not affiliated with, endorsed by or sponsored by Pey or Banco de México. CoDi is a registered trademark of Banco de México.

== External services ==

This plugin does not talk to Pey directly and never stores your Pey API key. It connects to a Cobro Inmediato backend, a service run by the operator who gave you your onboarding code, at the backend URL you enter in the plugin settings. That backend creates the charges in your own Pey account through the Pey API (https://api.pey.mx) and tells your store when a payment has been confirmed.

When a buyer chooses this payment method, the store sends the backend the order number, the amount, the payment concept and, only for push notifications, the buyer's 10-digit phone number. No other buyer data leaves your store.

Pey's terms of service and privacy policy are available at https://pey.mx/.

== Third-party code ==

The QR code on the payment page is drawn in the buyer's browser by QR Code Generator for JavaScript 2.0.4, by Kazuhiko Arase (MIT license), included unmodified in `assets/lib/qrcode-generator/`. "QR Code" is a registered trademark of DENSO WAVE INCORPORATED.

== Installation ==

1. Install and activate WooCommerce.
2. Upload the plugin to `/wp-content/plugins/cobro-inmediato` and activate it.
3. Open WooCommerce > Cobro Inmediato and follow the three steps to connect the store. You need the backend URL and the onboarding code from your operator, and your Pey API key.
4. Enable the payment method under WooCommerce > Settings > Payments.

== Changelog ==

= 0.1.0 =
* Initial release.
