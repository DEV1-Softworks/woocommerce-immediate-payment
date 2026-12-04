<?php
/**
 * What the payment page asks the store while the buyer pays.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Rest;

use CobroInmediato\Backend\BackendException;
use CobroInmediato\Backend\Charge;
use CobroInmediato\ChargeView;
use CobroInmediato\Connection;
use CobroInmediato\OrderCharges;
use CobroInmediato\Plugin;
use CobroInmediato\Settings;

defined( 'ABSPATH' ) || exit;

/**
 * The store's own REST routes for one order's charge.
 *
 * The browser never talks to the backend: it asks these routes, and the store asks the
 * backend with its signature. Both routes are public and take the order key as the
 * credential, like WooCommerce's own payment page. A wrong key and an order that does
 * not exist get the same answer.
 *
 *     GET  /cobro-inmediato/v1/orders/<id>/charge?key=<order key>
 *     POST /cobro-inmediato/v1/orders/<id>/method   {"key", "method", "phone"}
 */
final class ChargeRoutes {

	public const ROUTE_NAMESPACE = 'cobro-inmediato/v1';

	private const LOG_SOURCE = 'cobro-inmediato';

	/** The backend's refusals the buyer can do something about. The page has words for each. */
	private const BUYER_REFUSALS = array( 'charge_in_progress', 'charge_changed', 'push_pending', 'too_many_attempts' );

	/**
	 * Registers the routes. Hooked to `rest_api_init`.
	 */
	public static function register(): void {
		add_filter( 'rest_post_dispatch', array( self::class, 'never_cache' ), 10, 3 );

		$order_id = array(
			'type'     => 'integer',
			'required' => true,
			'minimum'  => 1,
		);
		$key      = array(
			'type'      => 'string',
			'required'  => true,
			'minLength' => 1,
			'maxLength' => 200,
		);
		register_rest_route(
			self::ROUTE_NAMESPACE,
			'/orders/(?P<order_id>\d+)/charge',
			array(
				'methods'             => 'GET',
				'callback'            => array( self::class, 'show' ),
				'permission_callback' => array( self::class, 'has_order_key' ),
				'args'                => array(
					'order_id' => $order_id,
					'key'      => $key,
				),
			)
		);
		register_rest_route(
			self::ROUTE_NAMESPACE,
			'/orders/(?P<order_id>\d+)/method',
			array(
				'methods'             => 'POST',
				'callback'            => array( self::class, 'choose' ),
				'permission_callback' => array( self::class, 'has_order_key' ),
				'args'                => array(
					'order_id' => $order_id,
					'key'      => $key,
					'method'   => array(
						'type'     => 'string',
						'required' => true,
						'enum'     => array( Charge::METHOD_QR, Charge::METHOD_PUSH, Charge::METHOD_LINK ),
					),
					'phone'    => array(
						'type'      => 'string',
						'maxLength' => 32,
					),
				),
			)
		);
	}

	/**
	 * Tells browsers and proxies to keep no answer of these routes, refusals included:
	 * a charge changes by the second, and the address carries the order key.
	 *
	 * @param mixed $response The answer about to be sent.
	 * @param mixed $server   The REST server.
	 * @param mixed $request  The request.
	 * @return mixed The same answer.
	 */
	public static function never_cache( $response, $server, $request ) {
		unset( $server );
		if (
			$response instanceof \WP_HTTP_Response
			&& $request instanceof \WP_REST_Request
			&& str_starts_with( $request->get_route(), '/' . self::ROUTE_NAMESPACE . '/orders/' )
		) {
			$response->header( 'Cache-Control', 'no-store' );
		}
		return $response;
	}

	/**
	 * Whether the request carries the key of the order it names.
	 *
	 * @param \WP_REST_Request $request The request.
	 * @return true|\WP_Error
	 *
	 * @phpstan-param \WP_REST_Request<array<string, mixed>> $request
	 */
	public static function has_order_key( \WP_REST_Request $request ): bool|\WP_Error {
		return null === self::order_of( $request ) ? self::refusal( 'not_found', 404 ) : true;
	}

	/**
	 * The order's charge as it stands. Applies a final status to the order.
	 *
	 * @param \WP_REST_Request $request The request.
	 *
	 * @phpstan-param \WP_REST_Request<array<string, mixed>> $request
	 */
	public static function show( \WP_REST_Request $request ): \WP_REST_Response|\WP_Error {
		$order   = self::order_of( $request );
		$charges = self::charges();
		if ( null === $order || null === $charges ) {
			return self::refusal( null === $order ? 'not_found' : 'unavailable', null === $order ? 404 : 503 );
		}
		try {
			return self::view( $charges->current( $order ), $order );
		} catch ( BackendException $error ) {
			return self::failure( $error, $order );
		}
	}

	/**
	 * Pays the order's charge with the method the buyer chose.
	 *
	 * @param \WP_REST_Request $request The request.
	 *
	 * @phpstan-param \WP_REST_Request<array<string, mixed>> $request
	 */
	public static function choose( \WP_REST_Request $request ): \WP_REST_Response|\WP_Error {
		$order   = self::order_of( $request );
		$charges = self::charges();
		if ( null === $order || null === $charges ) {
			return self::refusal( null === $order ? 'not_found' : 'unavailable', null === $order ? 404 : 503 );
		}
		$method = (string) $request->get_param( 'method' );
		if ( ! in_array( $method, Settings::methods(), true ) ) {
			return self::refusal( 'method_not_offered', 400 );
		}

		$extra = array();
		if ( Charge::METHOD_PUSH === $method ) {
			$phone = self::phone( (string) $request->get_param( 'phone' ) );
			if ( null === $phone ) {
				return self::refusal( 'invalid_phone', 400 );
			}
			$extra['phone'] = $phone;
		} elseif ( Charge::METHOD_LINK === $method ) {
			$extra['success_url'] = $order->get_checkout_order_received_url();
			$extra['back_url']    = $order->get_checkout_payment_url( true );
		}

		// An order that is not waiting for a payment gets nothing new to pay with.
		if ( $order->needs_payment() ) {
			try {
				return self::view( $charges->pay_with( $order, $method, $extra ), $order );
			} catch ( BackendException $error ) {
				if ( 'charge_closed' !== $error->error_code ) {
					return self::failure( $error, $order );
				}
			}
		}
		// The charge ended while the buyer was choosing, or the order did. Show what there is.
		try {
			return self::view( $charges->current( $order ), $order );
		} catch ( BackendException $error ) {
			return self::failure( $error, $order );
		}
	}

	/**
	 * A buyer's phone as CoDi takes it: ten digits. Null when it cannot be one.
	 *
	 * @param string $phone What the buyer typed.
	 */
	public static function phone( #[\SensitiveParameter] string $phone ): ?string {
		$digits = (string) preg_replace( '/[\s().+-]/', '', $phone );
		if ( 12 === strlen( $digits ) && str_starts_with( $digits, '52' ) ) {
			$digits = substr( $digits, 2 );
		}
		return 1 === preg_match( '/^[0-9]{10}$/', $digits ) ? $digits : null;
	}

	/**
	 * The order the request names, if the request carries its key and it is paid with this gateway.
	 *
	 * @param \WP_REST_Request $request The request.
	 *
	 * @phpstan-param \WP_REST_Request<array<string, mixed>> $request
	 */
	private static function order_of( \WP_REST_Request $request ): ?\WC_Order {
		$key   = $request->get_param( 'key' );
		$order = wc_get_order( (int) $request->get_param( 'order_id' ) );
		if ( ! $order instanceof \WC_Order || ! is_string( $key ) || '' === $key ) {
			return null;
		}
		if ( Plugin::GATEWAY_ID !== $order->get_payment_method() || ! hash_equals( $order->get_order_key(), $key ) ) {
			return null;
		}
		return $order;
	}

	/**
	 * The store's charges, or null when the store is not connected.
	 */
	private static function charges(): ?OrderCharges {
		$connection = Connection::current();
		return null === $connection ? null : new OrderCharges( $connection->client() );
	}

	/**
	 * The answer for the browser.
	 *
	 * @param Charge|null $charge The order's charge, if it has one.
	 * @param \WC_Order   $order  The order.
	 */
	private static function view( ?Charge $charge, \WC_Order $order ): \WP_REST_Response {
		return new \WP_REST_Response( ChargeView::of( $charge, $order->get_checkout_order_received_url(), time() ) );
	}

	/**
	 * The answer when the backend did not give a charge.
	 *
	 * A refusal the buyer can do something about goes to the page by its code. Anything
	 * else is the merchant's to know: it goes to WooCommerce's log, with the backend's
	 * error code and status and nothing of the request, and the buyer is told to wait.
	 *
	 * @param BackendException $error What went wrong.
	 * @param \WC_Order        $order The order.
	 */
	private static function failure( BackendException $error, \WC_Order $order ): \WP_Error {
		if ( 409 === $error->status && in_array( $error->error_code, self::BUYER_REFUSALS, true ) ) {
			return self::refusal( $error->error_code, 409, $error->retry_after );
		}
		wc_get_logger()->error(
			sprintf( 'Payment page of order %d: the backend answered %d (%s).', $order->get_id(), $error->status, $error->error_code ),
			array( 'source' => self::LOG_SOURCE )
		);
		return self::refusal( $error->is_temporary() ? 'try_again' : 'unavailable', 503 );
	}

	/**
	 * An error for the browser. The page has its own words for each code.
	 *
	 * @param string   $code        What happened.
	 * @param int      $status      The HTTP status.
	 * @param int|null $retry_after Seconds to wait before trying again, if known.
	 */
	private static function refusal( string $code, int $status, ?int $retry_after = null ): \WP_Error {
		$data = array( 'status' => $status );
		if ( null !== $retry_after ) {
			$data['retry_after'] = $retry_after;
		}
		return new \WP_Error( 'cobro_inmediato_' . $code, __( 'The payment could not be updated.', 'cobro-inmediato' ), $data );
	}
}
