<?php
/**
 * Signs the store's requests to the backend.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Backend;

defined( 'ABSPATH' ) || exit;

/**
 * Standard Webhooks signatures over the method, the path and the hash of the body.
 *
 * The scheme is described in docs/store-api.md, and the tests reproduce the vector the
 * backend's own tests use.
 */
final class RequestSigner {

	private const SECRET_PREFIX = 'whsec_';

	/**
	 * Constructor.
	 *
	 * @param string $store_id     The store's id at the backend.
	 * @param string $store_secret The secret the backend issued when the store connected.
	 */
	public function __construct(
		private readonly string $store_id,
		#[\SensitiveParameter]
		private readonly string $store_secret
	) {
	}

	/**
	 * The headers that sign one request. They are good for that request only.
	 *
	 * @param string      $method     The HTTP method.
	 * @param string      $path       The path as it is sent, with `?` and the query when there is one.
	 * @param string      $body       The body exactly as it is sent; empty when there is none.
	 * @param string|null $request_id An id for this request only. Generated when omitted.
	 * @param int|null    $timestamp  Seconds since the epoch. Now when omitted.
	 * @return array<string, string>
	 * @throws \RuntimeException When the store's secret is not one the backend issues.
	 */
	public function headers( string $method, string $path, string $body = '', ?string $request_id = null, ?int $timestamp = null ): array {
		$request_id ??= 'req_' . bin2hex( random_bytes( 16 ) );
		$timestamp  ??= time();
		$body_hash    = hash( 'sha256', $body );
		$payload      = strtoupper( $method ) . ' ' . $path . "\n" . $body_hash;
		$signature    = hash_hmac( 'sha256', $request_id . '.' . $timestamp . '.' . $payload, $this->key(), true );

		return array(
			'cobro-store-id'       => $this->store_id,
			'cobro-content-sha256' => $body_hash,
			'webhook-id'           => $request_id,
			'webhook-timestamp'    => (string) $timestamp,
			// phpcs:ignore WordPress.PHP.DiscouragedPHPFunctions.obfuscation_base64_encode -- The signature format is base64.
			'webhook-signature'    => 'v1,' . base64_encode( $signature ),
		);
	}

	/**
	 * The HMAC key: the base64-decoded part of the secret after its prefix.
	 *
	 * @throws \RuntimeException When the secret is not valid base64.
	 */
	private function key(): string {
		$encoded = str_starts_with( $this->store_secret, self::SECRET_PREFIX )
			? substr( $this->store_secret, strlen( self::SECRET_PREFIX ) )
			: $this->store_secret;
		// phpcs:ignore WordPress.PHP.DiscouragedPHPFunctions.obfuscation_base64_decode -- The secret is issued in base64.
		$key = base64_decode( $encoded, true );
		if ( false === $key || '' === $key ) {
			throw new \RuntimeException( 'The store secret is not valid.' );
		}
		return $key;
	}
}
