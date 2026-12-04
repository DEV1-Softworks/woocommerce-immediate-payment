<?php
/**
 * The merchant's settings of the payment method.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato;

defined( 'ABSPATH' ) || exit;

/**
 * Reads the gateway's settings where the gateway itself is not at hand.
 */
final class Settings {

	public const OPTION = 'woocommerce_cobro_inmediato_settings';

	/**
	 * Whether the merchant enabled the payment method.
	 */
	public static function is_enabled(): bool {
		$settings = get_option( self::OPTION, array() );
		return is_array( $settings ) && 'yes' === ( $settings['enabled'] ?? 'no' );
	}

	/**
	 * Whether the buyer may also pay through a payment link. Off unless the merchant turned it on.
	 */
	public static function offers_payment_link(): bool {
		$settings = get_option( self::OPTION, array() );
		return is_array( $settings ) && 'yes' === ( $settings['payment_link'] ?? 'no' );
	}

	/**
	 * The ways to pay the buyer can choose from, in the order they are shown.
	 *
	 * @return list<string>
	 */
	public static function methods(): array {
		$methods = array( Backend\Charge::METHOD_QR, Backend\Charge::METHOD_PUSH );
		if ( self::offers_payment_link() ) {
			$methods[] = Backend\Charge::METHOD_LINK;
		}
		return $methods;
	}
}
