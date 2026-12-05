<?php
/**
 * Unit tests run without WordPress: the few functions the plugin calls are faked.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

define( 'ABSPATH', __DIR__ . '/' ); // phpcs:ignore WordPress.NamingConventions.PrefixAllGlobals -- WordPress's own constant, which the plugin's files require.
define( 'DB_NAME', 'tienda' ); // phpcs:ignore WordPress.NamingConventions.PrefixAllGlobals -- WordPress's own constant, which names the order locks.
define( 'COBRO_INMEDIATO_VERSION', '0.0.0-test' );

spl_autoload_register(
	static function ( string $class_name ): void {
		$prefix = 'CobroInmediato\\';
		if ( str_starts_with( $class_name, $prefix ) ) {
			$path = dirname( __DIR__ ) . '/src/' . str_replace( '\\', '/', substr( $class_name, strlen( $prefix ) ) ) . '.php';
			if ( is_readable( $path ) ) {
				require $path;
			}
		}
	}
);

require __DIR__ . '/fakes/wordpress.php';
require __DIR__ . '/fakes/WC_Order.php';
require __DIR__ . '/fakes/fixtures.php';
