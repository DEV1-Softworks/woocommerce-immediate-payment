<?php
/**
 * One request at a time may close an order.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato;

defined( 'ABSPATH' ) || exit;

/**
 * A lock per order, held while a final charge status is applied to it.
 *
 * The buyer's page, a second tab and the backend's notification can all learn that a
 * charge was paid in the same second. WooCommerce has no lock of its own, and completing
 * an order twice sends its emails twice. This is a MySQL named lock: it is taken and
 * released in one statement each, and the database drops it by itself if the request dies.
 */
final class OrderLock {

	private const WAIT_SECONDS = 5;

	/**
	 * Takes the lock of an order, waiting a few seconds for whoever holds it.
	 *
	 * @param int $order_id The order.
	 * @return bool False only when another request still holds the lock.
	 */
	public static function acquire( int $order_id ): bool {
		global $wpdb;
		// phpcs:ignore WordPress.DB.DirectDatabaseQuery.DirectQuery, WordPress.DB.DirectDatabaseQuery.NoCaching -- A named lock has no WordPress API, and its answer must never come from a cache.
		$taken = $wpdb->get_var( $wpdb->prepare( 'SELECT GET_LOCK(%s, %d)', self::name( $order_id ), self::WAIT_SECONDS ) );
		// Anything but a plain "no" lets the request go on: a database without named locks
		// answers nothing, and an order must still be able to be paid there.
		return '0' !== (string) $taken;
	}

	/**
	 * Gives the lock of an order back.
	 *
	 * @param int $order_id The order.
	 */
	public static function release( int $order_id ): void {
		global $wpdb;
		// phpcs:ignore WordPress.DB.DirectDatabaseQuery.DirectQuery, WordPress.DB.DirectDatabaseQuery.NoCaching -- See acquire().
		$wpdb->get_var( $wpdb->prepare( 'SELECT RELEASE_LOCK(%s)', self::name( $order_id ) ) );
	}

	/**
	 * The lock's name. Named locks are shared by every database of the server, so the
	 * name carries this site's database and table prefix. At most 64 characters.
	 *
	 * @param int $order_id The order.
	 */
	private static function name( int $order_id ): string {
		global $wpdb;
		// A site on a database drop-in may not define DB_NAME at all.
		$database = defined( 'DB_NAME' ) ? (string) constant( 'DB_NAME' ) : '';
		return 'cobro_inmediato_' . md5( $database . '|' . $wpdb->prefix . '|' . $order_id );
	}
}
