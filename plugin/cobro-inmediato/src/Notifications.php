<?php
/**
 * What the store does when the backend says something happened to a charge.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato;

use CobroInmediato\Backend\BackendException;
use CobroInmediato\Backend\Charge;

defined( 'ABSPATH' ) || exit;

/**
 * Takes a notification whose signature was already verified (docs/notifications.md).
 *
 * A notification is a reason to ask, never the evidence. It names an order and a charge;
 * the store then reads that charge from the backend with its own signed request, and the
 * order moves by what that answer says (OrderCharges::apply()). A stolen `notify_secret`
 * alone therefore cannot mark an order as paid.
 *
 * Only the note about an extra payment is written from the notification itself: it tells
 * the merchant to look at their Pey account and never changes an order's status.
 */
final class Notifications {

	/** The notification was acted on, now or before. */
	public const DONE = 'done';

	/** Nothing here matches it, or it is of a kind this version does not know. A retry would not change that. */
	public const IGNORED = 'ignored';

	/** It is not a notification of the backend's contract. */
	public const MALFORMED = 'malformed';

	/** It could not be confirmed or applied right now. The backend should deliver it again. */
	public const LATER = 'later';

	private const TYPE_EXTRA_PAYMENT = 'charge.extra_payment';

	/** The status a charge has after each kind of notification that closes one. */
	private const STATUS_AFTER = array(
		'charge.paid'            => Charge::STATUS_PAID,
		'charge.expired'         => Charge::STATUS_EXPIRED,
		'charge.amount_mismatch' => Charge::STATUS_AMOUNT_MISMATCH,
	);

	/** Seconds to wait for the backend. It waits eight for the store's own answer. */
	private const CONFIRM_TIMEOUT = 5;

	private const LOG_SOURCE = 'cobro-inmediato';

	/**
	 * Constructor.
	 *
	 * @param OrderCharges $charges The store's charges.
	 */
	public function __construct( private readonly OrderCharges $charges ) {
	}

	/**
	 * Acts on one notification.
	 *
	 * @param string       $id    Its `webhook-id`, the same for every delivery of it.
	 * @param array<mixed> $event Its decoded body.
	 * @return string One of the constants of this class.
	 */
	public function take( string $id, array $event ): string {
		$type      = $event['type'] ?? null;
		$charge_id = $event['charge_id'] ?? null;
		$order_id  = $event['order_id'] ?? null;
		$key_hash  = $event['order_key_hash'] ?? null;
		if ( ! is_string( $type ) || ! is_string( $charge_id ) || ! is_string( $order_id ) || ! is_string( $key_hash ) ) {
			return self::MALFORMED;
		}
		if ( self::TYPE_EXTRA_PAYMENT !== $type && ! isset( self::STATUS_AFTER[ $type ] ) ) {
			return self::IGNORED;
		}
		// The id of a notification starts with the charge it is about.
		if ( 1 !== preg_match( '/^ch_[0-9a-f]{32}$/D', $charge_id ) || ! str_starts_with( $id, $charge_id . '.' ) ) {
			return self::MALFORMED;
		}

		$order = self::order_of( $order_id, $charge_id, $key_hash );
		if ( null === $order ) {
			return self::IGNORED;
		}

		try {
			$charge = $this->charges->current( $order, self::CONFIRM_TIMEOUT );
		} catch ( BackendException $error ) {
			self::log( $order, sprintf( 'could not be confirmed: the backend answered %d (%s). The backend will send it again.', $error->status, $error->error_code ) );
			return self::LATER;
		}
		if ( null === $charge ) {
			return self::IGNORED;
		}

		if ( self::TYPE_EXTRA_PAYMENT === $type ) {
			return $this->extra_payment( $order, $id, $event );
		}
		if ( self::STATUS_AFTER[ $type ] !== $charge->status ) {
			// The backend does not say so itself yet. Nothing was applied that it did not confirm.
			self::log( $order, sprintf( 'says "%s" but the charge is "%s". The backend will send it again.', self::STATUS_AFTER[ $type ], $charge->status ) );
			return self::LATER;
		}
		if ( Charge::STATUS_EXPIRED === $charge->status && 'unverified' === ( $event['reason'] ?? null ) ) {
			$noted = $this->charges->note_once(
				$order,
				$id,
				__( 'Cobro Inmediato: this charge was closed without Pey confirming that nothing was paid, because Pey could not be reached for a day. Check your Pey account for a payment of this order.', 'cobro-inmediato' )
			);
			return $noted ? self::DONE : self::LATER;
		}
		return self::DONE;
	}

	/**
	 * Tells the merchant about money the order did not need. Never changes the order's status.
	 *
	 * @param \WC_Order    $order The order.
	 * @param string       $id    The notification's id: one per extra payment.
	 * @param array<mixed> $event The notification.
	 */
	private function extra_payment( \WC_Order $order, string $id, array $event ): string {
		$payment     = is_array( $event['payment'] ?? null ) ? $event['payment'] : array();
		$transaction = $payment['transaction_id'] ?? null;
		$amount      = $payment['amount'] ?? null;
		if (
			! is_string( $transaction ) || 1 !== preg_match( '/^[0-9A-Za-z_-]{1,64}$/D', $transaction )
			|| ! is_string( $amount ) || 1 !== preg_match( '/^[0-9]{1,7}\.[0-9]{2}$/D', $amount )
		) {
			return self::MALFORMED;
		}

		if ( 'late' === ( $event['reason'] ?? null ) ) {
			/* translators: 1: an amount of money, 2: Pey's id of the payment. */
			$text = __( 'Cobro Inmediato: a payment of $%1$s arrived after this charge had expired (Pey transaction %2$s). The order was not changed. The money is in your Pey account: refund it from there if it is not owed.', 'cobro-inmediato' );
		} else {
			/* translators: 1: an amount of money, 2: Pey's id of the payment. */
			$text = __( 'Cobro Inmediato: a second payment of $%1$s arrived for this charge (Pey transaction %2$s). The order was not changed. The money is in your Pey account: refund it from there if it is not owed.', 'cobro-inmediato' );
		}
		return $this->charges->note_once( $order, $id, sprintf( $text, $amount, $transaction ) ) ? self::DONE : self::LATER;
	}

	/**
	 * The order a notification is about, if this store has it: an order of this gateway
	 * whose charge is the one named and whose key hashes to the one named.
	 *
	 * @param string $order_id  The order's id, as the backend holds it.
	 * @param string $charge_id The charge's id.
	 * @param string $key_hash  SHA-256 of the order key the charge was created with.
	 */
	private static function order_of( string $order_id, string $charge_id, string $key_hash ): ?\WC_Order {
		if ( 1 !== preg_match( '/^[1-9][0-9]{0,17}$/D', $order_id ) ) {
			return null;
		}
		$order = wc_get_order( (int) $order_id );
		if ( ! $order instanceof \WC_Order || Plugin::GATEWAY_ID !== $order->get_payment_method() ) {
			return null;
		}
		if ( $order->get_meta( OrderCharges::META_CHARGE_ID ) !== $charge_id || ! hash_equals( OrderCharges::key_hash_of( $order ), $key_hash ) ) {
			return null;
		}
		return $order;
	}

	/**
	 * Writes a line to WooCommerce's log: the order and what happened, nothing of the notification's content.
	 *
	 * @param \WC_Order $order The order.
	 * @param string    $what  What happened.
	 */
	private static function log( \WC_Order $order, string $what ): void {
		wc_get_logger()->warning(
			sprintf( 'A notification for order %d %s', $order->get_id(), $what ),
			array( 'source' => self::LOG_SOURCE )
		);
	}
}
