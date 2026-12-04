<?php
/**
 * The addresses and identifiers a store exchanges with the backend.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Backend;

defined( 'ABSPATH' ) || exit;

/**
 * Checks what an administrator types before anything is sent anywhere.
 */
final class Address {

	private const ONBOARDING_CODE = '/^(st_[0-9a-f]{24})\.[A-Za-z0-9_-]{43}$/';

	/**
	 * The backend's address reduced to its origin, or null when it is not acceptable.
	 *
	 * It must be `https`, with a host and nothing else: no credentials, path, query or
	 * fragment. Plain `http` is for local development only.
	 *
	 * @param string $url        What the administrator entered.
	 * @param bool   $allow_http Whether `http` is acceptable.
	 */
	public static function backend_url( string $url, bool $allow_http ): ?string {
		$parts = wp_parse_url( trim( $url ) );
		if ( ! is_array( $parts ) ) {
			return null;
		}
		$scheme  = strtolower( (string) ( $parts['scheme'] ?? '' ) );
		$host    = strtolower( (string) ( $parts['host'] ?? '' ) );
		$path    = (string) ( $parts['path'] ?? '' );
		$allowed = $allow_http ? array( 'https', 'http' ) : array( 'https' );
		$extras  = array_intersect_key( $parts, array_flip( array( 'user', 'pass', 'query', 'fragment' ) ) );
		if ( ! in_array( $scheme, $allowed, true ) || '' === $host || array() !== $extras || ! in_array( $path, array( '', '/' ), true ) ) {
			return null;
		}
		if ( 1 !== preg_match( '/^[a-z0-9.-]{1,253}$/', $host ) ) {
			return null;
		}
		return $scheme . '://' . $host . ( isset( $parts['port'] ) ? ':' . (int) $parts['port'] : '' );
	}

	/**
	 * The store id an onboarding code is for, or null when the text is not a code.
	 *
	 * A code is `<store id>.<secret>`. Nothing here says whether the code is still good:
	 * only the backend knows, and only by spending it.
	 *
	 * @param string $code The onboarding code.
	 */
	public static function store_id_of_code( #[\SensitiveParameter] string $code ): ?string {
		return 1 === preg_match( self::ONBOARDING_CODE, $code, $matches ) ? $matches[1] : null;
	}

	/**
	 * Whether a text has the shape of a store id.
	 *
	 * @param string $store_id The candidate.
	 */
	public static function is_store_id( string $store_id ): bool {
		return 1 === preg_match( '/^st_[0-9a-f]{24}$/', $store_id );
	}

	/**
	 * The URL the administrator saves in the Pey portal as the webhook of their API key.
	 *
	 * @param string $backend_url The backend's origin, as `backend_url()` returns it.
	 * @param string $store_id    The store's id.
	 */
	public static function pey_webhook_url( string $backend_url, string $store_id ): string {
		return $backend_url . '/v1/pey/webhooks/' . $store_id;
	}
}
