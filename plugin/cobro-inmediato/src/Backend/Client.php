<?php
/**
 * The plugin's only way out: signed requests to the Cobro Inmediato backend.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Backend;

defined( 'ABSPATH' ) || exit;

/**
 * Talks to the backend, server to server. The plugin never talks to Pey.
 *
 * Every method either returns what the backend answered or throws a BackendException
 * that names the backend's error code. Nothing is retried here: whether asking again is
 * safe depends on the request, and the caller knows.
 */
final class Client {

	private const TIMEOUT_READ  = 10;
	private const TIMEOUT_WRITE = 20;
	private const MAX_RESPONSE  = 65536;

	/**
	 * Constructor.
	 *
	 * @param string        $backend_url The backend's origin.
	 * @param string        $store_id    The store's id at the backend.
	 * @param RequestSigner $signer      Signs each request with the store's secret.
	 */
	public function __construct(
		private readonly string $backend_url,
		private readonly string $store_id,
		private readonly RequestSigner $signer
	) {
	}

	/**
	 * Connects a store: the one request that is not signed.
	 *
	 * The onboarding code is the credential. The Pey API key and webhook secret travel
	 * in this request and are kept nowhere on this side.
	 *
	 * @param string                $backend_url The backend's origin.
	 * @param array<string, string> $fields      `onboarding_code`, `pey_api_key`, `pey_webhook_secret` and `site_url`.
	 * @return array<mixed> The store's id and its two secrets.
	 * @throws BackendException When the backend refuses or cannot be reached.
	 */
	public static function connect( string $backend_url, #[\SensitiveParameter] array $fields ): array {
		return self::send( $backend_url . '/v1/stores/connect', 'POST', (string) wp_json_encode( $fields ), array(), self::TIMEOUT_WRITE );
	}

	/**
	 * The store as the backend knows it. A way to test the connection.
	 *
	 * @param int|null $timeout Seconds to wait, for a caller that has less time than usual.
	 * @return array<mixed>
	 * @throws BackendException When the backend refuses or cannot be reached.
	 */
	public function get_store( ?int $timeout = null ): array {
		return $this->signed( 'GET', '/v1/stores/' . $this->store_id, null, $timeout ?? self::TIMEOUT_READ );
	}

	/**
	 * Replaces the Pey webhook secret the backend keeps for this store.
	 *
	 * It travels in this request and is kept nowhere on this side. No signed request
	 * changes the Pey API key: that takes connecting again with a new onboarding code.
	 *
	 * @param string $pey_webhook_secret The secret Pey shows for the store's webhook URL.
	 * @throws BackendException When the backend refuses or cannot be reached.
	 */
	public function replace_pey_webhook_secret( #[\SensitiveParameter] string $pey_webhook_secret ): void {
		$this->signed( 'PUT', '/v1/stores/' . $this->store_id . '/pey-webhook-secret', array( 'pey_webhook_secret' => $pey_webhook_secret ), self::TIMEOUT_WRITE );
	}

	/**
	 * The charge of an order, created if the order has none. Safe to ask again.
	 *
	 * @param array<string, string> $fields The order and how the buyer wants to pay (docs/charges.md).
	 * @throws BackendException When the backend refuses or cannot be reached.
	 */
	public function create_charge( array $fields ): Charge {
		return Charge::from_array( $this->signed( 'POST', '/v1/charges', $fields, self::TIMEOUT_WRITE ) );
	}

	/**
	 * A charge as it stands.
	 *
	 * @param string   $charge_id The backend's id of the charge.
	 * @param int|null $timeout   Seconds to wait, for a caller that has less time than usual.
	 * @throws BackendException When the backend refuses or cannot be reached.
	 */
	public function get_charge( string $charge_id, ?int $timeout = null ): Charge {
		return Charge::from_array( $this->signed( 'GET', '/v1/charges/' . rawurlencode( $charge_id ), null, $timeout ?? self::TIMEOUT_READ ) );
	}

	/**
	 * Pays the same charge another way, or tries again after a failure.
	 *
	 * @param string                $charge_id The backend's id of the charge.
	 * @param array<string, string> $fields    `method` and what that method needs.
	 * @throws BackendException When the backend refuses or cannot be reached.
	 */
	public function switch_method( string $charge_id, array $fields ): Charge {
		$path = '/v1/charges/' . rawurlencode( $charge_id ) . '/switch-method';
		return Charge::from_array( $this->signed( 'POST', $path, $fields, self::TIMEOUT_WRITE ) );
	}

	/**
	 * Signs a request and sends it.
	 *
	 * @param string                     $method  The HTTP method.
	 * @param string                     $path    The path of the route.
	 * @param array<string, string>|null $fields  The JSON body, or null for none.
	 * @param int                        $timeout Seconds to wait for the answer.
	 * @return array<mixed>
	 * @throws BackendException When the backend refuses or cannot be reached.
	 */
	private function signed( string $method, string $path, #[\SensitiveParameter] ?array $fields, int $timeout ): array {
		$body = null === $fields ? '' : (string) wp_json_encode( $fields );
		try {
			$headers = $this->signer->headers( $method, $path, $body );
		} catch ( \RuntimeException ) {
			throw BackendException::not_authorized();
		}
		return self::send( $this->backend_url . $path, $method, $body, $headers, $timeout );
	}

	/**
	 * Sends one request and decodes the answer.
	 *
	 * @param string                $url     Where to.
	 * @param string                $method  The HTTP method.
	 * @param string                $body    The body, already encoded; empty for none.
	 * @param array<string, string> $headers The signature headers, if the request is signed.
	 * @param int                   $timeout Seconds to wait for the answer.
	 * @return array<mixed>
	 * @throws BackendException When the backend refuses, answers nonsense or cannot be reached.
	 */
	private static function send( string $url, string $method, #[\SensitiveParameter] string $body, array $headers, int $timeout ): array {
		$arguments = array(
			'method'              => $method,
			'timeout'             => $timeout,
			'redirection'         => 0,
			'user-agent'          => 'CobroInmediato-Plugin/' . COBRO_INMEDIATO_VERSION,
			'headers'             => $headers + array( 'Accept' => 'application/json' ),
			'limit_response_size' => self::MAX_RESPONSE,
		);
		if ( '' !== $body ) {
			$arguments['body']                    = $body;
			$arguments['headers']['Content-Type'] = 'application/json';
		}

		$response = wp_remote_request( $url, $arguments );
		if ( is_wp_error( $response ) ) {
			throw BackendException::unreachable();
		}

		$status = (int) wp_remote_retrieve_response_code( $response );
		$data   = json_decode( wp_remote_retrieve_body( $response ), true );
		if ( $status >= 200 && $status < 300 ) {
			if ( 204 === $status ) {
				return array();
			}
			if ( ! is_array( $data ) ) {
				throw BackendException::invalid_response( (int) $status );
			}
			return $data;
		}

		$retry_after = wp_remote_retrieve_header( $response, 'retry-after' );
		$refusal     = new BackendException(
			self::error_code( $status, $data ),
			$status,
			is_string( $retry_after ) && ctype_digit( $retry_after ) ? (int) $retry_after : null
		);
		throw $refusal;
	}

	/**
	 * The code of an error answer.
	 *
	 * The backend's own errors carry one. API Gateway's (a refused signature, a throttled
	 * request) do not.
	 *
	 * @param int   $status The HTTP status.
	 * @param mixed $data   The decoded body, whatever it was.
	 */
	private static function error_code( int $status, mixed $data ): string {
		$code = is_array( $data ) && is_array( $data['error'] ?? null ) ? ( $data['error']['code'] ?? null ) : null;
		if ( is_string( $code ) && 1 === preg_match( '/^[a-z_]{1,64}$/', $code ) ) {
			return $code;
		}
		return in_array( $status, array( 401, 403 ), true ) ? BackendException::NOT_AUTHORIZED : 'http_error';
	}
}
