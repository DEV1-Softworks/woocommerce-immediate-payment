<?php
/**
 * Plugin Name: Cobro Inmediato dev environment
 * Description: For the local store and the demo store, never a real one. Delivers every outgoing email to the Mailpit container.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

defined( 'ABSPATH' ) || exit;

add_action(
	'phpmailer_init',
	static function ( $phpmailer ): void {
		$host = getenv( 'COBRO_SMTP_HOST' );
		if ( ! is_string( $host ) || '' === $host ) {
			return;
		}

		$port = getenv( 'COBRO_SMTP_PORT' );

		// phpcs:disable WordPress.NamingConventions.ValidVariableName.UsedPropertyNotSnakeCase -- PHPMailer's API.
		$phpmailer->isSMTP();
		$phpmailer->Host        = $host;
		$phpmailer->Port        = is_string( $port ) && '' !== $port ? (int) $port : 1025;
		$phpmailer->SMTPAuth    = false;
		$phpmailer->SMTPAutoTLS = false;
		// phpcs:enable
	}
);

// WordPress defaults to wordpress@localhost, which PHPMailer rejects as an invalid address.
add_filter(
	'wp_mail_from',
	static function ( $from ) {
		return is_string( $from ) && str_ends_with( $from, '@localhost' ) ? 'tienda@cobro-inmediato.test' : $from;
	}
);
