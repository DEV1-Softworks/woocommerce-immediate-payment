<?php
/**
 * Removes what the plugin stored in the options table when it is deleted.
 *
 * Orders keep their charge ids: they are part of the store's sales records.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

defined( 'WP_UNINSTALL_PLUGIN' ) || exit;

delete_option( 'cobro_inmediato_connection' );
delete_option( 'woocommerce_cobro_inmediato_settings' );
wp_clear_scheduled_hook( 'cobro_inmediato_reconcile' );
