---
paths:
  - "plugin/**"
---

# WordPress plugin

- PHP 8.2+, WordPress 6.5+, WooCommerce 9+. Compatible with HPOS (`custom_order_tables`) and
  the Cart and Checkout blocks (`cart_checkout_blocks`); declare both.
- `make lint-plugin` must pass: syntax lint, PHPCS with the WordPress standard
  (`phpcs.xml.dist`), PHPStan level 8 with WordPress and WooCommerce stubs. CI also runs
  WordPress Plugin Check in strict mode on the output of `make plugin-dist`, so warnings fail.
- `Tested up to` in `readme.txt` must be the newest WordPress, or Plugin Check fails. Raise
  it only in a pull request whose browser tests pass: the `e2e` job in CI updates the local
  store to that version before it runs them, because the WordPress image can be a release
  behind.
- `make test-plugin` runs PHPUnit without WordPress: `tests/fakes/` stands in for the few
  functions the plugin calls. Add a fake only for a function the code under test calls, and
  keep logic out of classes that cannot be tested that way (`Gateway`, `BlocksPayment`).
- Every PHP file starts with `declare( strict_types=1 );` and an `ABSPATH` guard.
- Classes go in `src/` under the `CobroInmediato\` namespace, PSR-4 (file named after the
  class). Globals are prefixed `cobro_inmediato_` / `COBRO_INMEDIATO_`.
- Text domain `cobro-inmediato`. Every user-facing string is translatable, in English in the
  code, as one single-quoted literal. `es_MX` ships in `languages/`: after changing a text,
  run `make i18n`, translate the new entries in the `.po` and run it again.
  `TranslationsTest` fails until the template, the `.po` and the `.mo` agree with the code.
- Third-party Composer libraries are prefixed with Strauss into `vendor-prefixed/` so they
  cannot clash with other plugins. Never load an unprefixed runtime dependency.
- Orders are read and written through the WooCommerce CRUD API (`wc_get_order()`,
  `$order->update_meta_data()`), never post meta, so HPOS keeps working.
- The plugin talks only to the backend, server-side with `wp_remote_*`, signing each request
  with `store_secret`. The browser never sees the backend URL or any secret; it polls the
  plugin's own REST proxy, which requires the order key.
- Every backend call goes through `Backend\Client`, obtained from `Connection::current()`.
  It throws `BackendException` with the backend's error code and never retries. Build the
  exception with its named constructors (`BackendException::invalid_response()`): PHPCS and
  Plugin Check reject `throw new X( $value )` as unescaped output. Mark secrets
  `#[\SensitiveParameter]`, and never put a request value in an exception or a log line.
- An order changes because of a charge only in `OrderCharges::apply()`, which applies each
  final status once and only to an order still awaiting payment (`docs/plugin.md`). Check
  that a charge is the order's (`order_id`, `order_key_hash`) before applying it. A final
  status is applied under `OrderLock`, after reading the order's meta again: keep any new
  caller (the notification receiver, the reconciler) going through `apply()`.
- The payment page (`PaymentPage`, `assets/js/payment-page.js`) asks only the store's own
  routes (`Rest\ChargeRoutes`), whose credential is the order key: a wrong key, an unknown
  order and an order of another gateway get the same 404 before the backend is asked.
  The browser gets `ChargeView` and nothing else: no charge id, key hash or transaction id.
  A buyer's phone goes to the backend and is never stored or logged in WordPress.
- No inline scripts: page data goes in a `data-` attribute (a block theme renders the page
  before scripts are registered). The page script builds DOM nodes and text, never HTML.
- No script or style from a CDN. A third-party file is vendored unmodified under
  `assets/lib/<name>/` with a README (source, version, checksum, license); never in a
  folder named `vendor`, which `.distignore` drops from the installable plugin.
- One WooCommerce order has one charge (`docs/charges.md`): store its `charge_id` in order
  meta and ask for it again with the same amount instead of creating another. A charge that
  expired is final: cancel the order and send the buyer back to checkout; never reuse the
  order. Amounts go to the backend as text with two decimals, never as a float.
- The backend tells the plugin what happened to a charge at
  `/?rest_route=/cobro-inmediato/v1/notify` (`Rest\NotifyRoute`, `docs/notifications.md`).
  The signature is verified over the raw body with `notify_secret` before anything decodes
  it: the request is taken at `rest_pre_dispatch` and read with `get_body()`, never with
  `get_param()` or `get_json_params()`. Unverified is a 401 whatever the body holds.
- A notification is a reason to ask, never the evidence (`Notifications`): match the order
  by `charge_id` and `order_key_hash`, read the charge with `OrderCharges::current()`, and
  let that answer move the order. Never copy a status, an amount or a transaction id from a
  notification onto an order. `charge.extra_payment` adds a note through
  `OrderCharges::note_once()` and never changes an order's status.
- The same must work with no notification at all: `Reconciler` reads the charge of every
  order awaiting payment every five minutes. A new way to learn of a payment goes through
  `OrderCharges::current()` or `apply()` too, never around them.
- The payment link method is off by default and has its own setting, whose description
  says that a link can be paid by card and can still be paid after the order was cancelled.
- `store_secret` and `notify_secret` come from `wp-config.php` constants when defined,
  otherwise from the `cobro_inmediato_connection` option (autoload off), both through
  `Connection`. Never render them again after saving. The Pey API key passes through
  `Connection::establish()` only, the Pey webhook secret through that and
  `replace_pey_webhook_secret()`. Neither is ever persisted, logged, put in a `Flash`
  message or printed back into a form.
- A Pey API key travels only in the connect request, next to an onboarding code, and that
  is the only way to change one. Never add another form field, command or signed request
  that carries a Pey API key: a copy of what this site keeps must not be enough to change
  the account its buyers pay into. `Connection::establish()` refuses a store whose
  connection is in `wp-config.php`: new secrets would not reach the file.
- Admin actions (`Admin\ConnectionActions`, `Admin\OrderMetaBox`) are `admin-post.php`
  handlers: `current_user_can( 'manage_woocommerce' )`, then `check_admin_referer()` with
  the action's own name, both inside the function that reads `$_POST` or `$_GET`, then a
  redirect. The result reaches the next page through `Admin\Flash`. Tests call the method
  the handler wraps and assert that nothing happens without the capability or the nonce.
- A credential from a form goes through `Admin\Input::credential()`, never
  `sanitize_text_field()`, which alters some of them. Escape output late.
- A page with several forms prints each nonce with `wp_create_nonce()` in its own hidden
  field: `wp_nonce_field()` repeats the same id.
- Development-only files must be listed in `.distignore`.
- Keep the version in sync in three places: the plugin header, `COBRO_INMEDIATO_VERSION` and
  `Stable tag` in `readme.txt`.
