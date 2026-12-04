<?php
/**
 * The page where the buyer pays an order.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato;

use CobroInmediato\Backend\BackendException;
use CobroInmediato\Rest\ChargeRoutes;

defined( 'ABSPATH' ) || exit;

/**
 * Shows the QR, the request to a phone or the payment link on WooCommerce's order-pay page.
 *
 * The page is drawn by a script that asks the store's own REST routes (Rest\ChargeRoutes)
 * every few seconds. The server only prints the frame, the order's total and what the
 * script needs: where to ask, the order key and the texts in the site's language. That
 * goes in an attribute of the frame, not in an inline script: a block theme renders the
 * page before any script is registered, and a strict content security policy allows it.
 */
final class PaymentPage {

	private const HANDLE       = 'cobro-inmediato-payment-page';
	private const QR_HANDLE    = 'cobro-inmediato-qrcode';
	private const QR_VERSION   = '2.0.4';
	private const POLL_SECONDS = 3;

	/** Seconds the order-received page may wait for the backend before it is shown anyway. */
	private const RETURN_TIMEOUT = 4;
	private const ASSETS_FOLDER  = 'assets/';

	/**
	 * Registers the scripts and the style. Hooked to `wp_enqueue_scripts`.
	 *
	 * On the payment page of an order of this gateway the style goes in the head, so the
	 * page does not change shape while it loads.
	 */
	public static function register_assets(): void {
		self::register();
		if ( ! function_exists( 'is_checkout_pay_page' ) || ! is_checkout_pay_page() ) {
			return;
		}
		$order = wc_get_order( absint( get_query_var( 'order-pay' ) ) );
		if ( $order instanceof \WC_Order && Plugin::GATEWAY_ID === $order->get_payment_method() ) {
			wp_enqueue_style( self::HANDLE );
		}
	}

	/**
	 * Registers the scripts and the style, once. A block theme renders the page, and so
	 * calls render(), before `wp_enqueue_scripts`.
	 */
	private static function register(): void {
		if ( wp_script_is( self::HANDLE, 'registered' ) ) {
			return;
		}
		$base = plugin_dir_url( COBRO_INMEDIATO_PLUGIN_FILE ) . self::ASSETS_FOLDER;
		wp_register_style( self::HANDLE, $base . 'css/payment-page.css', array(), COBRO_INMEDIATO_VERSION );
		wp_register_script( self::QR_HANDLE, $base . 'lib/qrcode-generator/qrcode.js', array(), self::QR_VERSION, true );
		wp_register_script( self::HANDLE, $base . 'js/payment-page.js', array( self::QR_HANDLE ), COBRO_INMEDIATO_VERSION, true );
	}

	/**
	 * Prints the payment page of an order. Hooked to `woocommerce_receipt_cobro_inmediato`.
	 *
	 * WooCommerce only gets here after checking the order key of the URL.
	 *
	 * @param mixed $order_id The order being paid.
	 */
	public static function render( $order_id ): void {
		$order = wc_get_order( is_numeric( $order_id ) ? (int) $order_id : 0 );
		if ( ! $order instanceof \WC_Order ) {
			return;
		}

		self::register();
		wp_enqueue_style( self::HANDLE );
		wp_enqueue_script( self::HANDLE );

		echo '<section class="cobro-inmediato-payment">';
		printf(
			'<p class="cobro-inmediato-payment__total">%s <strong>%s</strong></p>',
			esc_html__( 'Total to pay:', 'cobro-inmediato' ),
			wp_kses_post( $order->get_formatted_order_total() )
		);
		printf(
			'<div id="cobro-inmediato-payment-app" class="cobro-inmediato-payment__app" data-config="%s"></div>',
			esc_attr( (string) wp_json_encode( self::script_data( $order ) ) )
		);
		printf(
			'<noscript><p>%s</p></noscript>',
			esc_html__( 'Paying with CoDi needs JavaScript. Turn it on in your browser and reload this page.', 'cobro-inmediato' )
		);
		echo '</section>';
	}

	/**
	 * Checks the order's charge when the buyer lands on the order-received page while the
	 * order still awaits payment, as after paying through a payment link. Hooked to
	 * `template_redirect`, so the page that follows already shows what was found.
	 *
	 * Nothing is shown if it fails: the notification or the next scheduled check follows.
	 */
	public static function after_return(): void {
		if ( ! function_exists( 'is_order_received_page' ) || ! is_order_received_page() ) {
			return;
		}
		$order = wc_get_order( absint( get_query_var( 'order-received' ) ) );
		// phpcs:ignore WordPress.Security.NonceVerification.Recommended -- The order key is the credential, as on WooCommerce's own page.
		$key = isset( $_GET['key'] ) ? sanitize_text_field( wp_unslash( $_GET['key'] ) ) : '';
		if (
			! $order instanceof \WC_Order
			|| Plugin::GATEWAY_ID !== $order->get_payment_method()
			|| ! $order->needs_payment()
			|| '' === $key
			|| ! hash_equals( $order->get_order_key(), $key )
		) {
			return;
		}
		$connection = Connection::current();
		if ( null === $connection ) {
			return;
		}
		try {
			( new OrderCharges( $connection->client() ) )->current( $order, self::RETURN_TIMEOUT );
		} catch ( BackendException ) {
			// The buyer still gets their page. The order moves when the backend can be asked.
			return;
		}
	}

	/**
	 * What the script needs to draw the page.
	 *
	 * @param \WC_Order $order The order being paid.
	 * @return array<string, mixed>
	 */
	private static function script_data( \WC_Order $order ): array {
		$routes = ChargeRoutes::ROUTE_NAMESPACE . '/orders/' . $order->get_id();
		return array(
			'chargeUrl'   => add_query_arg( 'key', rawurlencode( $order->get_order_key() ), rest_url( $routes . '/charge' ) ),
			'methodUrl'   => rest_url( $routes . '/method' ),
			'orderKey'    => $order->get_order_key(),
			'methods'     => Settings::methods(),
			'phone'       => self::phone_of( $order ),
			'checkoutUrl' => wc_get_checkout_url(),
			'pollSeconds' => self::POLL_SECONDS,
			'i18n'        => self::texts(),
		);
	}

	/**
	 * The phone the form starts with: the order's, but only for the customer who owns it.
	 *
	 * The order key opens this page, and a link with the key can be forwarded. A guest
	 * types the number, or lets the browser fill it in.
	 *
	 * @param \WC_Order $order The order being paid.
	 */
	private static function phone_of( \WC_Order $order ): string {
		$customer = $order->get_customer_id();
		if ( $customer < 1 || get_current_user_id() !== $customer ) {
			return '';
		}
		return (string) ChargeRoutes::phone( $order->get_billing_phone() );
	}

	/**
	 * Every text of the page, in the site's language.
	 *
	 * @return array<string, string>
	 */
	private static function texts(): array {
		return array(
			'loading'         => __( 'Preparing your payment…', 'cobro-inmediato' ),
			'methodsLabel'    => __( 'How do you want to pay?', 'cobro-inmediato' ),
			'methodQr'        => __( 'QR code', 'cobro-inmediato' ),
			'methodPush'      => __( 'Request to my phone', 'cobro-inmediato' ),
			'methodLink'      => __( 'Payment link', 'cobro-inmediato' ),
			'qrTitle'         => __( 'Scan this code with your banking app', 'cobro-inmediato' ),
			'qrStep1'         => __( 'Open your bank\'s app and choose CoDi.', 'cobro-inmediato' ),
			'qrStep2'         => __( 'Scan the code and check the amount.', 'cobro-inmediato' ),
			'qrStep3'         => __( 'Approve the payment. This page updates by itself.', 'cobro-inmediato' ),
			'qrAlt'           => __( 'CoDi QR code to pay this order', 'cobro-inmediato' ),
			'qrOnPhone'       => __( 'On this phone? Choose "Request to my phone" instead.', 'cobro-inmediato' ),
			'pushTitle'       => __( 'Get the request in your banking app', 'cobro-inmediato' ),
			'pushHelp'        => __( 'Enter the 10-digit mobile number registered with CoDi at your bank.', 'cobro-inmediato' ),
			'pushPhone'       => __( 'Mobile number', 'cobro-inmediato' ),
			'pushSend'        => __( 'Send request', 'cobro-inmediato' ),
			/* translators: %s: the last four digits of a phone number. */
			'pushSent'        => __( 'We sent a payment request to the phone ending in %s. Open your banking app and approve it.', 'cobro-inmediato' ),
			'pushOther'       => __( 'Use another number', 'cobro-inmediato' ),
			'linkTitle'       => __( 'Pay on Pey\'s secure page', 'cobro-inmediato' ),
			'linkOpen'        => __( 'Open the payment link', 'cobro-inmediato' ),
			'linkHelp'        => __( 'The link opens in a new tab. Come back here when you are done: this page updates by itself.', 'cobro-inmediato' ),
			/* translators: %s: the time left, as minutes and seconds. */
			'timeLeft'        => __( 'Time left to pay: %s', 'cobro-inmediato' ),
			'checking'        => __( 'Time is up. We are checking whether your payment arrived…', 'cobro-inmediato' ),
			'working'         => __( 'One moment…', 'cobro-inmediato' ),
			'paid'            => __( 'Payment received. Thank you! Taking you to your order…', 'cobro-inmediato' ),
			'expired'         => __( 'The time to pay ran out and this order was cancelled. Nothing was charged.', 'cobro-inmediato' ),
			'expiredAction'   => __( 'Place the order again', 'cobro-inmediato' ),
			'mismatch'        => __( 'We received a payment for a different amount. The store is reviewing it and will contact you.', 'cobro-inmediato' ),
			'choose'          => __( 'Choose how you want to pay.', 'cobro-inmediato' ),
			'failed'          => __( 'That way of paying could not be set up. Try again, or choose another one.', 'cobro-inmediato' ),
			'failedPhone'     => __( 'Your bank did not take the request for that number. Check that it is registered with CoDi, or pay with the QR code.', 'cobro-inmediato' ),
			'invalidPhone'    => __( 'Enter the 10 digits of your mobile number.', 'cobro-inmediato' ),
			/* translators: %s: a number of minutes. */
			'pushPending'     => __( 'A payment request is already waiting on a phone. You can send one to another number in about %s min.', 'cobro-inmediato' ),
			'tooManyAttempts' => __( 'This order has used all its payment attempts. Pay with the one on screen, or wait for it to expire and place the order again.', 'cobro-inmediato' ),
			'inProgress'      => __( 'Your payment is being prepared. Give it a few seconds.', 'cobro-inmediato' ),
			'tryAgain'        => __( 'We could not reach the payment service. Trying again…', 'cobro-inmediato' ),
			'unavailable'     => __( 'This payment method is not available right now. Please try again later.', 'cobro-inmediato' ),
		);
	}
}
