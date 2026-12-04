<?php
/**
 * A charge as the buyer's browser sees it.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato;

use CobroInmediato\Backend\Charge;

defined( 'ABSPATH' ) || exit;

/**
 * What the payment page needs and nothing else: no ids of the backend, no secrets.
 */
final class ChargeView {

	/** The order has no charge yet. */
	public const STATUS_NONE = 'none';

	/**
	 * The view of an order's charge.
	 *
	 * @param Charge|null $charge   The charge, or null when the order has none yet.
	 * @param string      $paid_url Where the buyer goes once the order is paid.
	 * @param int         $now      The current time, in seconds since the epoch.
	 * @return array<string, mixed>
	 */
	public static function of( ?Charge $charge, string $paid_url, int $now ): array {
		if ( null === $charge ) {
			return array( 'status' => self::STATUS_NONE );
		}

		// What is on screen can run out before the charge does (docs/charges.md).
		$expires_at = strtotime( $charge->payable_until ?? $charge->expires_at );
		$view       = array(
			'status'     => $charge->status,
			'method'     => $charge->method,
			// Seconds left, by this server's clock: the buyer's own clock may be off.
			'expires_in' => false === $expires_at ? 0 : max( 0, $expires_at - $now ),
		);
		if ( Charge::STATUS_PENDING === $charge->status ) {
			if ( null !== $charge->qr_string ) {
				$view['qr_string'] = $charge->qr_string;
			}
			if ( null !== $charge->payment_link_url ) {
				$view['payment_link_url'] = $charge->payment_link_url;
			}
			if ( $charge->push_sent ) {
				$view['push_sent']   = true;
				$view['phone_last4'] = (string) $charge->phone_last4;
			}
		}
		if ( $charge->is_open() && null !== $charge->failure_code ) {
			$view['failure'] = array(
				'method' => (string) $charge->failure_method,
				'code'   => $charge->failure_code,
			);
		}
		if ( Charge::STATUS_PAID === $charge->status ) {
			$view['redirect'] = $paid_url;
		}
		return $view;
	}
}
