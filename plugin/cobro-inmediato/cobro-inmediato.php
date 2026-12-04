<?php
/**
 * Plugin Name:       Cobro Inmediato for WooCommerce
 * Description:       Instant CoDi payments for WooCommerce, powered by the Pey API. Not affiliated with Pey or Banco de México.
 * Version:           0.1.0
 * Requires at least: 6.5
 * Requires PHP:      8.2
 * Requires Plugins:  woocommerce
 * Author:            DEV1 Softworks
 * License:           GPL-2.0-or-later
 * License URI:       https://www.gnu.org/licenses/gpl-2.0.html
 * Text Domain:       cobro-inmediato
 * Domain Path:       /languages
 * WC requires at least: 9.0
 * WC tested up to:   11.3
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

defined( 'ABSPATH' ) || exit;

define( 'COBRO_INMEDIATO_VERSION', '0.1.0' );
define( 'COBRO_INMEDIATO_PLUGIN_FILE', __FILE__ );

// Classes live in src/ under the CobroInmediato namespace, one file per class (PSR-4).
spl_autoload_register(
	static function ( string $class_name ): void {
		$prefix = 'CobroInmediato\\';
		if ( ! str_starts_with( $class_name, $prefix ) ) {
			return;
		}
		$path = __DIR__ . '/src/' . str_replace( '\\', '/', substr( $class_name, strlen( $prefix ) ) ) . '.php';
		if ( is_readable( $path ) ) {
			require $path;
		}
	}
);

\CobroInmediato\Plugin::boot();
