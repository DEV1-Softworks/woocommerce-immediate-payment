<?php
/**
 * Tells a notification of the backend from anything else.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Backend;

defined( 'ABSPATH' ) || exit;

/**
 * Standard Webhooks verification of what the backend sends (docs/notifications.md).
 *
 * The signature is over `<webhook-id>.<webhook-timestamp>.<body>`, the body byte for byte
 * as it arrived, made with the store's `notify_secret`. It is checked before the body is
 * read as anything, and the tests verify the vector the backend's own tests send.
 */
final class NotificationSignature {

	/** How far from this server's clock a notification's timestamp may be, in seconds. */
	public const TOLERANCE = 300;

	private const SECRET_PREFIX = 'whsec_';

	/** A header may carry several signatures while a secret is being replaced. No more than these are tried. */
	private const MAX_SIGNATURES = 5;

	/**
	 * Whether the notification was signed with the secret, for this body, around now.
	 *
	 * @param string $secret     The store's `notify_secret`.
	 * @param string $id         The `webhook-id` header.
	 * @param string $timestamp  The `webhook-timestamp` header.
	 * @param string $signatures The `webhook-signature` header.
	 * @param string $body       The body exactly as it arrived.
	 * @param int    $now        The current time, in seconds since the epoch.
	 */
	public static function is_valid(
		#[\SensitiveParameter] string $secret,
		string $id,
		string $timestamp,
		string $signatures,
		string $body,
		int $now
	): bool {
		if ( 1 !== preg_match( '/^[A-Za-z0-9_.-]{1,200}$/D', $id ) || 1 !== preg_match( '/^[0-9]{1,12}$/D', $timestamp ) ) {
			return false;
		}
		if ( abs( $now - (int) $timestamp ) > self::TOLERANCE ) {
			return false;
		}
		$key = self::key( $secret );
		if ( null === $key ) {
			return false;
		}

		// phpcs:ignore WordPress.PHP.DiscouragedPHPFunctions.obfuscation_base64_encode -- The signature format is base64.
		$expected = base64_encode( hash_hmac( 'sha256', $id . '.' . $timestamp . '.' . $body, $key, true ) );
		$valid    = false;
		foreach ( array_slice( explode( ' ', $signatures ), 0, self::MAX_SIGNATURES ) as $candidate ) {
			// Every candidate is compared, in constant time each.
			if ( str_starts_with( $candidate, 'v1,' ) && hash_equals( $expected, substr( $candidate, 3 ) ) ) {
				$valid = true;
			}
		}
		return $valid;
	}

	/**
	 * The HMAC key: the base64-decoded part of the secret after its prefix. Null when it is not one.
	 *
	 * @param string $secret The store's `notify_secret`.
	 */
	private static function key( #[\SensitiveParameter] string $secret ): ?string {
		$encoded = str_starts_with( $secret, self::SECRET_PREFIX ) ? substr( $secret, strlen( self::SECRET_PREFIX ) ) : $secret;
		// phpcs:ignore WordPress.PHP.DiscouragedPHPFunctions.obfuscation_base64_decode -- The secret is issued in base64.
		$key = base64_decode( $encoded, true );
		return false === $key || '' === $key ? null : $key;
	}
}
