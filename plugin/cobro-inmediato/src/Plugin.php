<?php
/**
 * Wires the plugin into WordPress and WooCommerce.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato;

use Automattic\WooCommerce\Blocks\Payments\PaymentMethodRegistry;
use Automattic\WooCommerce\Utilities\FeaturesUtil;

defined( 'ABSPATH' ) || exit;

/**
 * The hooks of the plugin, in one place.
 */
final class Plugin {

	public const GATEWAY_ID = 'cobro_inmediato';

	/**
	 * Registers the hooks. Called once, when the plugin file is loaded.
	 */
	public static function boot(): void {
		add_action( 'before_woocommerce_init', array( self::class, 'declare_compatibility' ) );
		add_filter( 'woocommerce_payment_gateways', array( self::class, 'add_gateway' ) );
		add_action( 'woocommerce_blocks_payment_method_type_registration', array( self::class, 'add_blocks_method' ) );
		add_action( 'rest_api_init', array( Rest\ChargeRoutes::class, 'register' ) );
		add_action( 'rest_api_init', array( Rest\NotifyRoute::class, 'register' ) );
		add_action( 'template_redirect', array( PaymentPage::class, 'after_return' ) );

		// phpcs:ignore WordPress.WP.CronInterval.ChangeDetected -- The interval is five minutes (Reconciler::add_interval()): a payment whose notification was lost should not wait longer.
		add_filter( 'cron_schedules', array( Reconciler::class, 'add_interval' ) );
		add_action( 'init', array( Reconciler::class, 'schedule' ) );
		add_action( Reconciler::HOOK, array( Reconciler::class, 'run' ) );
		add_filter( 'woocommerce_cancel_unpaid_order', array( Reconciler::class, 'spare_from_stock_timer' ), 20, 2 );
		register_deactivation_hook( COBRO_INMEDIATO_PLUGIN_FILE, array( Reconciler::class, 'unschedule' ) );
		add_action( 'wp_enqueue_scripts', array( PaymentPage::class, 'register_assets' ) );
		add_action( 'woocommerce_receipt_' . self::GATEWAY_ID, array( PaymentPage::class, 'render' ) );

		if ( defined( 'WP_CLI' ) && WP_CLI ) {
			\WP_CLI::add_command( 'cobro-inmediato', Cli\Command::class );
		}
	}

	/**
	 * Tells WooCommerce the plugin works with HPOS and with the Cart and Checkout blocks.
	 */
	public static function declare_compatibility(): void {
		if ( ! class_exists( FeaturesUtil::class ) ) {
			return;
		}
		FeaturesUtil::declare_compatibility( 'custom_order_tables', COBRO_INMEDIATO_PLUGIN_FILE, true );
		FeaturesUtil::declare_compatibility( 'cart_checkout_blocks', COBRO_INMEDIATO_PLUGIN_FILE, true );
	}

	/**
	 * Adds the gateway to WooCommerce's list.
	 *
	 * @param mixed $gateways The gateways registered so far.
	 * @return array<mixed>
	 */
	public static function add_gateway( $gateways ): array {
		$gateways   = is_array( $gateways ) ? $gateways : array();
		$gateways[] = Gateway::class;
		return $gateways;
	}

	/**
	 * Adds the payment method to the block-based checkout.
	 *
	 * @param PaymentMethodRegistry $registry The block checkout's payment methods.
	 */
	public static function add_blocks_method( PaymentMethodRegistry $registry ): void {
		$registry->register( new BlocksPayment() );
	}
}
