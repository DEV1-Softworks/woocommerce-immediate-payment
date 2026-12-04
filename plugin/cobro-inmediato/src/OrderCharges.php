<?php
/**
 * The charge of a WooCommerce order, and what its status does to the order.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato;

use CobroInmediato\Backend\BackendException;
use CobroInmediato\Backend\Charge;
use CobroInmediato\Backend\Client;

defined( 'ABSPATH' ) || exit;

/**
 * One order has one charge (docs/charges.md).
 *
 * Asking for the charge of an order is safe to repeat: the backend answers with the one
 * the order already has. A charge that reached a final status moves the order once:
 * paid completes it, expired cancels it and a payment of another amount puts it on hold.
 * An expired charge is never reopened; the buyer places a new order.
 */
final class OrderCharges {

	public const META_CHARGE_ID  = '_cobro_inmediato_charge_id';
	public const META_STATUS     = '_cobro_inmediato_charge_status';
	public const META_EXPIRES_AT = '_cobro_inmediato_expires_at';
	public const META_APPLIED    = '_cobro_inmediato_applied_status';
	public const META_NOTED      = '_cobro_inmediato_noted';

	/** How many notes written once an order remembers. A charge has a handful at most. */
	private const NOTED_KEPT = 50;

	/**
	 * Seconds after a charge's expiry in which the backend is expected to say how it ended:
	 * it asks Pey about every instrument first, and then tells the store.
	 */
	public const GRACE_AFTER_EXPIRY = 1800;

	/**
	 * Constructor.
	 *
	 * @param Client $client The store's signed client.
	 */
	public function __construct( private readonly Client $client ) {
	}

	/**
	 * The charge of an order, created if the order has none, and applied to the order.
	 *
	 * @param \WC_Order             $order  The order to collect.
	 * @param string                $method How the buyer starts paying: one of Charge::METHOD_*.
	 * @param array<string, string> $extra  What the method needs: `phone`, or `success_url` and `back_url`.
	 * @throws BackendException When the backend refuses, cannot be reached or answers about another order.
	 */
	public function open( \WC_Order $order, string $method = Charge::METHOD_QR, array $extra = array() ): Charge {
		$amount   = self::amount_of( $order );
		$key_hash = self::key_hash_of( $order );
		$charge   = $this->client->create_charge(
			array(
				'order_id'       => (string) $order->get_id(),
				'order_key_hash' => $key_hash,
				'amount'         => $amount,
				'concept'        => self::concept_of( $order ),
				'method'         => $method,
			) + $extra
		);
		if ( ! $this->is_of( $order, $charge ) || $charge->amount !== $amount ) {
			throw BackendException::invalid_response();
		}
		$this->apply( $order, $charge );
		return $charge;
	}

	/**
	 * The charge the order already has, read again from the backend and applied.
	 *
	 * @param \WC_Order $order   The order.
	 * @param int|null  $timeout Seconds to wait for the backend, for a caller that has less time than usual.
	 * @return Charge|null Null when the order has no charge yet.
	 * @throws BackendException When the backend refuses, cannot be reached or answers about another order.
	 */
	public function current( \WC_Order $order, ?int $timeout = null ): ?Charge {
		$charge_id = $order->get_meta( self::META_CHARGE_ID );
		if ( ! is_string( $charge_id ) || '' === $charge_id ) {
			return null;
		}
		$charge = $this->client->get_charge( $charge_id, $timeout );
		if ( $charge->charge_id !== $charge_id || ! $this->is_of( $order, $charge ) ) {
			throw BackendException::invalid_response();
		}
		$this->apply( $order, $charge );
		return $charge;
	}

	/**
	 * Pays the order's charge another way, or tries again after a failure.
	 *
	 * An order that has no charge yet gets one, starting with this method.
	 *
	 * @param \WC_Order             $order  The order.
	 * @param string                $method One of Charge::METHOD_*.
	 * @param array<string, string> $extra  What the method needs: `phone`, or `success_url` and `back_url`.
	 * @throws BackendException When the backend refuses, cannot be reached or answers about another order.
	 */
	public function pay_with( \WC_Order $order, string $method, #[\SensitiveParameter] array $extra = array() ): Charge {
		$charge_id = $order->get_meta( self::META_CHARGE_ID );
		if ( ! is_string( $charge_id ) || '' === $charge_id ) {
			return $this->open( $order, $method, $extra );
		}
		$charge = $this->client->switch_method( $charge_id, array( 'method' => $method ) + $extra );
		if ( $charge->charge_id !== $charge_id || ! $this->is_of( $order, $charge ) ) {
			throw BackendException::invalid_response();
		}
		$this->apply( $order, $charge );
		return $charge;
	}

	/**
	 * Records the charge on the order and, when its status is final, moves the order.
	 *
	 * A final status is applied once, and only to an order that is still waiting for its
	 * payment. Anything else gets a note for the merchant and no change of status. Two
	 * requests can learn of the same final status at the same moment (the buyer's page,
	 * another tab, the backend's notification): the order's lock lets one of them in.
	 *
	 * @param \WC_Order $order  The order.
	 * @param Charge    $charge Its charge, as the backend just answered.
	 */
	public function apply( \WC_Order $order, Charge $charge ): void {
		if ( $charge->is_open() ) {
			$this->remember( $order, $charge );
			$order->save();
			return;
		}
		if ( ! OrderLock::acquire( $order->get_id() ) ) {
			// Another request is closing this order right now. It will finish the job.
			return;
		}
		try {
			$this->close( $order, $charge );
		} finally {
			OrderLock::release( $order->get_id() );
		}
	}

	/**
	 * Adds a note to the order unless a note with the same key was added before.
	 *
	 * For what the backend may tell more than once and must be told to the merchant once.
	 * It runs under the order's lock, with the order's meta read again from the database.
	 *
	 * @param \WC_Order $order The order.
	 * @param string    $key   What makes the note one of a kind: the id of the notification.
	 * @param string    $note  The note, for the merchant.
	 * @return bool True when the order has the note, from now or from before. False when
	 *              another request holds the order and this one should be tried again.
	 */
	public function note_once( \WC_Order $order, string $key, string $note ): bool {
		if ( ! OrderLock::acquire( $order->get_id() ) ) {
			return false;
		}
		try {
			$order->read_meta_data( true );
			$noted = $order->get_meta( self::META_NOTED );
			$noted = is_array( $noted ) ? array_values( array_filter( $noted, 'is_string' ) ) : array();
			if ( in_array( $key, $noted, true ) ) {
				return true;
			}
			// The note first: if the request dies in between, a note twice is better than none.
			$order->add_order_note( $note );
			$noted[] = $key;
			$order->update_meta_data( self::META_NOTED, array_slice( $noted, -self::NOTED_KEPT ) );
			$order->save();
			return true;
		} finally {
			OrderLock::release( $order->get_id() );
		}
	}

	/**
	 * Whether the order is still waiting for a charge that can end on its own.
	 *
	 * True from the moment the order has a charge until that charge reached a final status,
	 * and no longer than a while after the time it was last seen to run out: a store that
	 * lost its backend must not keep unpaid orders open for ever.
	 *
	 * @param \WC_Order $order The order.
	 * @param int       $now   The current time, in seconds since the epoch.
	 */
	public static function awaits_its_charge( \WC_Order $order, int $now ): bool {
		$charge_id  = $order->get_meta( self::META_CHARGE_ID );
		$applied    = $order->get_meta( self::META_APPLIED );
		$expires_at = $order->get_meta( self::META_EXPIRES_AT );
		if ( ! is_string( $charge_id ) || '' === $charge_id || ( is_string( $applied ) && '' !== $applied ) ) {
			return false;
		}
		$expires = is_string( $expires_at ) ? strtotime( $expires_at ) : false;
		return false !== $expires && $now < $expires + self::GRACE_AFTER_EXPIRY;
	}

	/**
	 * Writes what the order remembers of its charge. The caller saves.
	 *
	 * @param \WC_Order $order  The order.
	 * @param Charge    $charge Its charge.
	 */
	private function remember( \WC_Order $order, Charge $charge ): void {
		$order->update_meta_data( self::META_CHARGE_ID, $charge->charge_id );
		$order->update_meta_data( self::META_STATUS, $charge->status );
		$order->update_meta_data( self::META_EXPIRES_AT, $charge->expires_at );
	}

	/**
	 * Applies a final status to the order, unless it was applied before. Runs under the order's lock.
	 *
	 * @param \WC_Order $order  The order.
	 * @param Charge    $charge Its charge, in a final status.
	 */
	private function close( \WC_Order $order, Charge $charge ): void {
		// From the database, not from this request's copy: another request may have just closed it.
		$order->read_meta_data( true );
		$this->remember( $order, $charge );
		$applied = $order->get_meta( self::META_APPLIED );
		if ( $applied === $charge->status ) {
			$order->save();
			return;
		}
		// Not saved yet: it is written together with the order's new status, in one save,
		// so a request that dies in between cannot leave a paid order marked as handled.
		$order->update_meta_data( self::META_APPLIED, $charge->status );

		// An order that already took a final status is not waiting either, whatever this
		// request's copy of its status says.
		$closed_before = is_string( $applied ) && '' !== $applied;
		if ( $closed_before || ! $order->has_status( array( 'pending', 'failed' ) ) ) {
			$order->save();
			$order->add_order_note(
				sprintf(
					/* translators: 1: the status of the charge, 2: the status of the order. */
					__( 'Cobro Inmediato: the charge of this order ended as "%1$s" while the order was already "%2$s". Nothing was changed. If a payment was received, review it in your Pey account.', 'cobro-inmediato' ),
					$charge->status,
					$order->get_status()
				)
			);
			return;
		}

		switch ( $charge->status ) {
			case Charge::STATUS_PAID:
				$order->add_order_note( __( 'Cobro Inmediato: Pey confirmed the CoDi payment.', 'cobro-inmediato' ) );
				$order->payment_complete( (string) $charge->transaction_id );
				break;
			case Charge::STATUS_EXPIRED:
				$order->update_status( 'cancelled', __( 'Cobro Inmediato: the time to pay ran out with no payment.', 'cobro-inmediato' ) );
				break;
			case Charge::STATUS_AMOUNT_MISMATCH:
				$order->set_transaction_id( (string) $charge->transaction_id );
				$order->update_status( 'on-hold', __( 'Cobro Inmediato: a payment arrived for an amount other than the order total. Review it in your Pey account before fulfilling or refunding.', 'cobro-inmediato' ) );
				break;
		}
		// Each of those saves the order. This one only matters if a filter kept WooCommerce from doing it.
		$order->save();
	}

	/**
	 * The order total as the backend takes it: text with exactly two decimals.
	 *
	 * @param \WC_Order $order The order.
	 */
	public static function amount_of( \WC_Order $order ): string {
		return (string) wc_format_decimal( $order->get_total(), 2 );
	}

	/**
	 * SHA-256 of the order key, which is all the backend ever sees of it.
	 *
	 * @param \WC_Order $order The order.
	 */
	public static function key_hash_of( \WC_Order $order ): string {
		return hash( 'sha256', $order->get_order_key() );
	}

	/**
	 * What the buyer's bank shows for the payment. The backend cuts it to 40 plain characters.
	 *
	 * @param \WC_Order $order The order.
	 */
	public static function concept_of( \WC_Order $order ): string {
		/* translators: %s: the order number. */
		$concept = sprintf( __( 'Order %s', 'cobro-inmediato' ), $order->get_order_number() );
		/**
		 * Filters the concept of an order's payment.
		 *
		 * @param string    $concept The concept.
		 * @param \WC_Order $order   The order.
		 */
		$filtered = (string) apply_filters( 'cobro_inmediato_charge_concept', $concept, $order );
		return '' !== trim( $filtered ) ? $filtered : $concept;
	}

	/**
	 * Whether a charge the backend returned is the charge of this order.
	 *
	 * @param \WC_Order $order  The order.
	 * @param Charge    $charge The charge.
	 */
	private function is_of( \WC_Order $order, Charge $charge ): bool {
		return (string) $order->get_id() === $charge->order_id
			&& hash_equals( self::key_hash_of( $order ), $charge->order_key_hash );
	}
}
