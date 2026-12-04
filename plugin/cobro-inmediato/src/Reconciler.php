<?php
/**
 * Asks the backend about orders that are still waiting for their payment.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato;

use CobroInmediato\Backend\BackendException;

defined( 'ABSPATH' ) || exit;

/**
 * The store's own look at its open charges, every few minutes.
 *
 * A notification can be late or lost (the site was down, a firewall dropped it) and a buyer
 * can close the payment page right after paying. So the store does not depend on either:
 * on a schedule it reads the charge of every order of this gateway that still awaits
 * payment, and applies what the backend answers through OrderCharges, like everything else.
 */
final class Reconciler {

	public const HOOK     = 'cobro_inmediato_reconcile';
	public const INTERVAL = 'cobro_inmediato_five_minutes';

	private const EVERY_SECONDS = 300;

	/** Orders looked at in one run, oldest first. An order leaves the list when its charge ends. */
	private const BATCH = 50;

	/** Seconds one run may take. WP-Cron runs inside a visitor's request on many sites. */
	private const TIME_BUDGET = 20;

	/** Seconds to wait for the backend on each order. */
	private const TIMEOUT = 5;

	private const LOG_SOURCE = 'cobro-inmediato';

	/**
	 * Adds the five-minute interval to WP-Cron's. Hooked to `cron_schedules`.
	 *
	 * @param mixed $schedules The intervals registered so far.
	 * @return array<mixed>
	 */
	public static function add_interval( $schedules ): array {
		$schedules                   = is_array( $schedules ) ? $schedules : array();
		$schedules[ self::INTERVAL ] = array(
			'interval' => self::EVERY_SECONDS,
			'display'  => __( 'Every five minutes (Cobro Inmediato)', 'cobro-inmediato' ),
		);
		return $schedules;
	}

	/**
	 * Makes sure the run is scheduled. Hooked to `init`.
	 */
	public static function schedule(): void {
		if ( false === wp_next_scheduled( self::HOOK ) ) {
			wp_schedule_event( time() + self::EVERY_SECONDS, self::INTERVAL, self::HOOK );
		}
	}

	/**
	 * Takes the run off the schedule. Called when the plugin is deactivated.
	 */
	public static function unschedule(): void {
		wp_clear_scheduled_hook( self::HOOK );
	}

	/**
	 * One run. Hooked to the scheduled event.
	 */
	public static function run(): void {
		$connection = Connection::current();
		if ( null === $connection || ! function_exists( 'wc_get_orders' ) ) {
			return;
		}
		$orders = wc_get_orders(
			array(
				'type'           => 'shop_order',
				'status'         => array( 'wc-pending', 'wc-failed' ),
				'payment_method' => Plugin::GATEWAY_ID,
				'limit'          => self::BATCH,
				'orderby'        => 'date',
				'order'          => 'ASC',
			)
		);
		self::check( new OrderCharges( $connection->client() ), is_array( $orders ) ? $orders : array(), time() + self::TIME_BUDGET );
	}

	/**
	 * Reads the charge of each order and applies it.
	 *
	 * The run ends early when the backend cannot be reached, since the next order would
	 * fare no better, and when its time is up. Whatever was not looked at waits for the
	 * next run: nothing here has to happen now.
	 *
	 * @param OrderCharges $charges  The store's charges.
	 * @param array<mixed> $orders   The orders awaiting payment.
	 * @param int          $deadline When to stop, in seconds since the epoch.
	 * @return int How many orders were read from the backend.
	 */
	public static function check( OrderCharges $charges, array $orders, int $deadline ): int {
		$checked = 0;
		foreach ( $orders as $order ) {
			if ( time() >= $deadline ) {
				break;
			}
			if ( ! $order instanceof \WC_Order || Plugin::GATEWAY_ID !== $order->get_payment_method() ) {
				continue;
			}
			try {
				if ( null !== $charges->current( $order, self::TIMEOUT ) ) {
					++$checked;
				}
			} catch ( BackendException $error ) {
				wc_get_logger()->warning(
					sprintf( 'The charge of order %d could not be checked: the backend answered %d (%s).', $order->get_id(), $error->status, $error->error_code ),
					array( 'source' => self::LOG_SOURCE )
				);
				if ( $error->is_temporary() || BackendException::NOT_AUTHORIZED === $error->error_code ) {
					break;
				}
			}
		}//end foreach
		return $checked;
	}

	/**
	 * Keeps WooCommerce's hold-stock timer from cancelling an order whose charge can still
	 * be paid. Hooked to `woocommerce_cancel_unpaid_order`.
	 *
	 * That timer knows nothing of the charge: with a short "Hold stock" setting it would
	 * cancel an order minutes before the buyer's QR runs out, and a payment made in between
	 * would land on a cancelled order. The charge's own expiry cancels the order instead.
	 *
	 * @param mixed $cancel Whether WooCommerce is about to cancel the order.
	 * @param mixed $order  The order.
	 * @return mixed False for an order still waiting for its charge; otherwise as it came.
	 */
	public static function spare_from_stock_timer( $cancel, $order ) {
		if (
			$order instanceof \WC_Order
			&& Plugin::GATEWAY_ID === $order->get_payment_method()
			&& OrderCharges::awaits_its_charge( $order, time() )
		) {
			return false;
		}
		return $cancel;
	}
}
