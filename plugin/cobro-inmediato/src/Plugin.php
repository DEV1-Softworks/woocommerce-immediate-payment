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

		add_action( 'init', array( self::class, 'load_translations' ) );
		// After WooCommerce added its own menu, which this page goes under.
		add_action( 'admin_menu', array( Admin\ConnectionPage::class, 'add_menu' ), 60 );
		add_action( 'admin_enqueue_scripts', array( Admin\ConnectionPage::class, 'enqueue' ) );
		add_action( 'admin_init', array( Admin\ConnectionActions::class, 'register' ) );
		add_action( 'add_meta_boxes', array( Admin\OrderMetaBox::class, 'add' ), 10, 2 );
		add_action( 'admin_post_' . Admin\OrderMetaBox::ACTION, array( Admin\OrderMetaBox::class, 'handle_check' ) );
		add_filter( 'plugin_action_links_' . plugin_basename( COBRO_INMEDIATO_PLUGIN_FILE ), array( self::class, 'action_links' ) );

		if ( defined( 'WP_CLI' ) && WP_CLI ) {
			\WP_CLI::add_command( 'cobro-inmediato', Cli\Command::class );
		}
	}

	/**
	 * Loads the translations that ship with the plugin (`languages/`).
	 *
	 * WordPress looks by itself only where translations from WordPress.org are installed.
	 */
	public static function load_translations(): void {
		// phpcs:ignore PluginCheck.CodeAnalysis.DiscouragedFunctions.load_plugin_textdomainFound -- Not needed for a plugin hosted on WordPress.org; this one ships its own translations.
		load_plugin_textdomain( 'cobro-inmediato', false, dirname( plugin_basename( COBRO_INMEDIATO_PLUGIN_FILE ) ) . '/languages' );
	}

	/**
	 * Adds the plugin's two pages to its row in the list of plugins.
	 *
	 * @param mixed $links The links of the row so far.
	 * @return array<mixed>
	 */
	public static function action_links( $links ): array {
		$links = is_array( $links ) ? $links : array();
		return array(
			'connection' => sprintf( '<a href="%1$s">%2$s</a>', esc_url( Admin\ConnectionPage::url() ), esc_html__( 'Connection', 'cobro-inmediato' ) ),
			'settings'   => sprintf( '<a href="%1$s">%2$s</a>', esc_url( Admin\ConnectionPage::settings_url() ), esc_html__( 'Settings', 'cobro-inmediato' ) ),
		) + $links;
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
