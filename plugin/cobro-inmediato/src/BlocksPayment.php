<?php
/**
 * The payment method in the Cart and Checkout blocks.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato;

use Automattic\WooCommerce\Blocks\Payments\Integrations\AbstractPaymentMethodType;

defined( 'ABSPATH' ) || exit;

/**
 * Registers the gateway with the block-based checkout.
 *
 * The block checkout places the order through the same `process_payment()` as the
 * classic one. This class only tells the block what to show.
 */
final class BlocksPayment extends AbstractPaymentMethodType {

	private const SCRIPT_HANDLE = 'cobro-inmediato-blocks';

	/**
	 * The name of the payment method: the gateway's id.
	 *
	 * @var string
	 */
	protected $name = Plugin::GATEWAY_ID;

	/**
	 * Nothing to prepare: everything is read from the gateway when it is needed.
	 */
	public function initialize(): void {
	}

	/**
	 * Whether the block checkout should offer the method.
	 */
	public function is_active(): bool {
		$gateway = $this->gateway();
		return null !== $gateway && $gateway->is_available();
	}

	/**
	 * The script that registers the method with the block checkout.
	 *
	 * @return array<int, string>
	 */
	public function get_payment_method_script_handles(): array {
		wp_register_script(
			self::SCRIPT_HANDLE,
			plugin_dir_url( COBRO_INMEDIATO_PLUGIN_FILE ) . 'assets/js/blocks-payment-method.js',
			array( 'wc-blocks-registry', 'wc-settings', 'wp-element', 'wp-html-entities' ),
			COBRO_INMEDIATO_VERSION,
			true
		);
		return array( self::SCRIPT_HANDLE );
	}

	/**
	 * What the script needs to show the method.
	 *
	 * @return array<string, mixed>
	 */
	public function get_payment_method_data(): array {
		$gateway = $this->gateway();
		return array(
			'title'       => null === $gateway ? '' : $gateway->get_title(),
			'description' => null === $gateway ? '' : $gateway->get_description(),
			'supports'    => null === $gateway ? array() : array_values( array_filter( $gateway->supports, array( $gateway, 'supports' ) ) ),
			'maxAmount'   => Gateway::MAX_AMOUNT,
		);
	}

	/**
	 * The gateway, as WooCommerce built it.
	 */
	private function gateway(): ?Gateway {
		$gateway = WC()->payment_gateways()->payment_gateways()[ Plugin::GATEWAY_ID ] ?? null;
		return $gateway instanceof Gateway ? $gateway : null;
	}
}
