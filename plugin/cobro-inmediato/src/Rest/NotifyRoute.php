<?php
/**
 * Where the backend tells the store what happened to a charge.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Rest;

use CobroInmediato\Backend\NotificationSignature;
use CobroInmediato\Connection;
use CobroInmediato\Notifications;
use CobroInmediato\OrderCharges;

defined( 'ABSPATH' ) || exit;

/**
 * The receiver of the backend's notifications (docs/notifications.md).
 *
 *     POST /?rest_route=/cobro-inmediato/v1/notify
 *
 * The route is public: its credential is the signature, made with the store's
 * `notify_secret` over the raw body. Nothing reads the body as JSON before that signature
 * is verified. WordPress would, to validate a route's parameters before calling it, so the
 * request is taken at `rest_pre_dispatch`, ahead of that.
 *
 * | Answer | When |
 * | 200    | Acted on, already acted on, or about nothing this store has |
 * | 400    | Signed by the backend but not a notification of its contract |
 * | 401    | Not verified: no or wrong signature, a timestamp too far off, a store not connected |
 * | 503    | Could not be confirmed with the backend right now; it will be sent again |
 */
final class NotifyRoute {

	public const ROUTE = '/notify';

	/** A notification is a few hundred bytes. Nothing larger is even checked. */
	private const MAX_BODY = 16384;

	private const STATUS = array(
		Notifications::DONE      => 200,
		Notifications::IGNORED   => 200,
		Notifications::MALFORMED => 400,
		Notifications::LATER     => 503,
	);

	/**
	 * Registers the route. Hooked to `rest_api_init`.
	 */
	public static function register(): void {
		add_filter( 'rest_pre_dispatch', array( self::class, 'intercept' ), 10, 3 );
		register_rest_route(
			ChargeRoutes::ROUTE_NAMESPACE,
			self::ROUTE,
			array(
				'methods'             => 'POST',
				'callback'            => array( self::class, 'receive' ),
				// Public on purpose: receive() verifies the signature, which is the credential.
				'permission_callback' => '__return_true',
			)
		);
	}

	/**
	 * Takes a notification before WordPress looks into its body.
	 *
	 * @param mixed $result  What an earlier filter answered, if any did.
	 * @param mixed $server  The REST server.
	 * @param mixed $request The request.
	 * @return mixed The answer to a notification; anything else as it came.
	 */
	public static function intercept( $result, $server, $request ) {
		unset( $server );
		if ( null !== $result || ! $request instanceof \WP_REST_Request ) {
			return $result;
		}
		$route = '/' . ChargeRoutes::ROUTE_NAMESPACE . self::ROUTE;
		if ( 'POST' !== $request->get_method() || rtrim( $request->get_route(), '/' ) !== $route ) {
			return $result;
		}
		return self::receive( $request );
	}

	/**
	 * Verifies a notification, and only then reads it and acts on it.
	 *
	 * @param \WP_REST_Request $request The request.
	 *
	 * @phpstan-param \WP_REST_Request<array<string, mixed>> $request
	 */
	public static function receive( \WP_REST_Request $request ): \WP_REST_Response {
		$body       = $request->get_body();
		$id         = (string) $request->get_header( 'webhook-id' );
		$connection = Connection::current();
		$verified   = null !== $connection
			&& strlen( $body ) <= self::MAX_BODY
			&& NotificationSignature::is_valid(
				$connection->notify_secret(),
				$id,
				(string) $request->get_header( 'webhook-timestamp' ),
				(string) $request->get_header( 'webhook-signature' ),
				$body,
				time()
			);
		if ( ! $verified ) {
			return self::answer( 401, 'not_verified' );
		}

		// Verified: from here on the body is the backend's.
		$event = json_decode( $body, true, 8 );
		if ( ! is_array( $event ) ) {
			return self::answer( 400, Notifications::MALFORMED );
		}
		$outcome = ( new Notifications( new OrderCharges( $connection->client() ) ) )->take( $id, $event );
		return self::answer( self::STATUS[ $outcome ] ?? 503, $outcome );
	}

	/**
	 * The answer to the backend, which only reads its status.
	 *
	 * @param int    $status The HTTP status.
	 * @param string $result One word for whoever reads the backend's or the site's logs.
	 */
	private static function answer( int $status, string $result ): \WP_REST_Response {
		$response = new \WP_REST_Response( array( 'result' => $result ), $status );
		$response->header( 'Cache-Control', 'no-store' );
		return $response;
	}
}
