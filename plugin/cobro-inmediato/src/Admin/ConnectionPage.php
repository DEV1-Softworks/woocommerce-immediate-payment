<?php
/**
 * The page where a store is connected to its backend.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Admin;

use CobroInmediato\Backend\Address;
use CobroInmediato\Backend\BackendException;
use CobroInmediato\Connection;
use CobroInmediato\Plugin;
use CobroInmediato\Settings;

defined( 'ABSPATH' ) || exit;

/**
 * WooCommerce > Cobro Inmediato.
 *
 * A store that is not connected gets the wizard: the two values its operator sent, the
 * webhook URL to save in the Pey portal, and the two Pey credentials, all in one form
 * and one request. A connected store gets the state of its connection and what can be
 * done with it. No secret is ever printed here: not the store's two, and not Pey's,
 * which this site does not have.
 */
final class ConnectionPage {

	public const SLUG = 'cobro-inmediato';

	private const HANDLE         = 'cobro-inmediato-admin';
	private const STATUS_TIMEOUT = 5;

	/**
	 * The page's hook suffix, once the menu is registered.
	 *
	 * @var string|null
	 */
	private static ?string $hook = null;

	/**
	 * Adds the page under WooCommerce's menu.
	 */
	public static function add_menu(): void {
		$hook       = add_submenu_page(
			'woocommerce',
			__( 'Cobro Inmediato: connection', 'cobro-inmediato' ),
			__( 'Cobro Inmediato', 'cobro-inmediato' ),
			ConnectionActions::CAPABILITY,
			self::SLUG,
			array( self::class, 'render' )
		);
		self::$hook = is_string( $hook ) ? $hook : null;
	}

	/**
	 * The page's address.
	 */
	public static function url(): string {
		return admin_url( 'admin.php?page=' . self::SLUG );
	}

	/**
	 * The address of the payment method's settings.
	 */
	public static function settings_url(): string {
		return admin_url( 'admin.php?page=wc-settings&tab=checkout&section=' . Plugin::GATEWAY_ID );
	}

	/**
	 * Loads the page's script and style, on this page only.
	 *
	 * @param mixed $hook The hook suffix of the admin page being shown.
	 */
	public static function enqueue( $hook ): void {
		if ( null === self::$hook || self::$hook !== $hook ) {
			return;
		}
		wp_enqueue_style( self::HANDLE, plugins_url( 'assets/css/admin.css', COBRO_INMEDIATO_PLUGIN_FILE ), array(), COBRO_INMEDIATO_VERSION );
		wp_enqueue_script( self::HANDLE, plugins_url( 'assets/js/admin-connection.js', COBRO_INMEDIATO_PLUGIN_FILE ), array(), COBRO_INMEDIATO_VERSION, true );
	}

	/**
	 * Prints the page.
	 */
	public static function render(): void {
		if ( ! current_user_can( ConnectionActions::CAPABILITY ) ) {
			return;
		}
		$said       = ConnectionActions::said();
		$connection = Connection::current();

		echo '<div class="wrap cobro-inmediato-admin">';
		echo '<h1>' . esc_html__( 'Cobro Inmediato', 'cobro-inmediato' ) . '</h1>';
		if ( null !== $said ) {
			printf(
				'<div class="notice notice-%1$s"><p>%2$s</p></div>',
				esc_attr( $said['type'] ),
				esc_html( $said['text'] )
			);
		}

		if ( null === $connection ) {
			self::render_not_connected( $said['keep'] ?? array() );
		} else {
			self::render_connected( $connection, $said['keep'] ?? array() );
		}
		echo '</div>';
	}

	/**
	 * The wizard, for a store that is not connected.
	 *
	 * @param array<string, string> $kept What the administrator entered before, without the secrets.
	 */
	private static function render_not_connected( array $kept ): void {
		echo '<p class="cobro-inmediato-lead">' . esc_html__( 'Connect this store to its Cobro Inmediato backend to charge with CoDi. The backend creates the charges in your own Pey account. Your Pey API key is sent to it once, encrypted there, and never stored in WordPress.', 'cobro-inmediato' ) . '</p>';

		if ( Connection::is_fixed() ) {
			echo '<div class="notice notice-warning inline"><p>' . esc_html__( 'Part of this store\'s connection is defined in wp-config.php, but it is incomplete or not valid, so the store is not connected. The four COBRO_INMEDIATO_ constants must all be defined there, or none.', 'cobro-inmediato' ) . '</p></div>';
			return;
		}
		self::render_connect_form( $kept, false );
	}

	/**
	 * The state of the connection and what can be done with it.
	 *
	 * @param Connection            $connection The store's connection.
	 * @param array<string, string> $kept       What the administrator entered before, without the secrets.
	 */
	private static function render_connected( Connection $connection, array $kept ): void {
		$store = null;
		$error = null;
		try {
			$store = $connection->client()->get_store( self::STATUS_TIMEOUT );
		} catch ( BackendException $caught ) {
			$error = $caught;
		}

		echo '<h2>' . esc_html__( 'Connection', 'cobro-inmediato' ) . '</h2>';
		echo '<table class="form-table" role="presentation"><tbody>';

		self::row_start( __( 'Status', 'cobro-inmediato' ) );
		if ( null === $error ) {
			$active = 'active' === ( $store['status'] ?? null );
			printf(
				'<span class="cobro-inmediato-status %1$s">%2$s</span>',
				$active ? 'is-ok' : 'is-problem',
				$active
					? esc_html__( 'Connected. The backend accepts this store\'s requests.', 'cobro-inmediato' )
					: esc_html__( 'The backend answered, but this store is not active there. Ask your operator.', 'cobro-inmediato' )
			);
		} else {
			printf( '<span class="cobro-inmediato-status is-problem">%s</span>', esc_html( self::status_problem( $error ) ) );
		}
		self::row_end();

		self::row_start( __( 'Backend', 'cobro-inmediato' ) );
		echo '<code>' . esc_html( $connection->backend_url ) . '</code>';
		self::row_end();

		self::row_start( __( 'Store id', 'cobro-inmediato' ) );
		echo '<code>' . esc_html( $connection->store_id ) . '</code>';
		self::row_end();

		$site_url = is_array( $store ) && is_string( $store['site_url'] ?? null ) ? $store['site_url'] : '';
		if ( '' !== $site_url ) {
			self::row_start( __( 'The backend notifies this store at', 'cobro-inmediato' ) );
			echo '<code>' . esc_html( $site_url ) . '</code>';
			echo '<p class="description">' . esc_html__( 'Payments are also checked every five minutes, so an order is completed even if a notification cannot reach this address.', 'cobro-inmediato' ) . '</p>';
			self::row_end();
		}

		$connected_at = Connection::is_fixed() ? null : Connection::connected_at();
		if ( null !== $connected_at ) {
			self::row_start( __( 'Connected since', 'cobro-inmediato' ) );
			echo esc_html( (string) wp_date( get_option( 'date_format' ) . ' ' . get_option( 'time_format' ), $connected_at ) );
			self::row_end();
		}

		self::row_start( __( 'Webhook URL in Pey', 'cobro-inmediato' ) );
		printf( '<code id="cobro-inmediato-webhook-url">%s</code> ', esc_html( $connection->pey_webhook_url() ) );
		self::copy_button( 'cobro-inmediato-webhook-url' );
		echo '<p class="description">' . esc_html__( 'This must be the webhook URL saved in the Pey portal for your API key. A Pey API key has one webhook URL, so do not share the key with another integration.', 'cobro-inmediato' ) . '</p>';
		self::row_end();

		self::row_start( __( 'Payment method', 'cobro-inmediato' ) );
		echo esc_html(
			Settings::is_enabled()
				? __( 'Enabled: buyers can choose it at checkout.', 'cobro-inmediato' )
				: __( 'Not enabled yet: buyers do not see it at checkout.', 'cobro-inmediato' )
		);
		printf( ' <a href="%1$s">%2$s</a>', esc_url( self::settings_url() ), esc_html__( 'Payment method settings', 'cobro-inmediato' ) );
		self::row_end();

		echo '</tbody></table>';

		self::render_pey_webhook_secret_form();

		if ( Connection::is_fixed() ) {
			echo '<p class="description">' . esc_html__( 'This connection is defined in wp-config.php. To change it or remove it, edit that file. To connect again, remove the four COBRO_INMEDIATO_ constants from it first: a new connection issues new secrets.', 'cobro-inmediato' ) . '</p>';
			return;
		}

		echo '<h2>' . esc_html__( 'Connect again', 'cobro-inmediato' ) . '</h2>';
		echo '<p>' . esc_html__( 'Needed to charge with another Pey API key, and when the backend stopped accepting this store or your operator asked you to. It takes a new onboarding code issued for this store, and replaces both Pey credentials and the secrets kept in this site.', 'cobro-inmediato' ) . '</p>';
		echo '<p>' . esc_html__( 'If the API key changes, do it while no order is waiting to be paid: a payment made to a charge of the old key cannot be confirmed with the new one.', 'cobro-inmediato' ) . '</p>';
		echo '<details class="cobro-inmediato-details"' . ( array() !== $kept ? ' open' : '' ) . '><summary>' . esc_html__( 'I have a new onboarding code', 'cobro-inmediato' ) . '</summary>';
		self::render_connect_form( array_filter( $kept ) + array( 'backend_url' => $connection->backend_url ), true );
		echo '</details>';

		echo '<h2>' . esc_html__( 'Disconnect', 'cobro-inmediato' ) . '</h2>';
		echo '<p>' . esc_html__( 'Forgets the connection kept in this site. Orders can no longer be paid with CoDi, and orders still awaiting their payment are no longer checked. The store at the backend and your Pey account are not touched.', 'cobro-inmediato' ) . '</p>';
		printf(
			'<form method="post" action="%1$s" data-cobro-confirm="%2$s">',
			esc_url( admin_url( 'admin-post.php' ) ),
			esc_attr__( 'Disconnect this store? Orders cannot be paid with CoDi until it is connected again, and that takes a new onboarding code.', 'cobro-inmediato' )
		);
		self::action_fields( ConnectionActions::DISCONNECT );
		printf( '<p><button type="submit" class="button button-link-delete">%s</button></p>', esc_html__( 'Disconnect this store', 'cobro-inmediato' ) );
		echo '</form>';
	}

	/**
	 * The connect form: one request with the code and both Pey credentials.
	 *
	 * @param array<string, string> $kept      What the administrator entered before, without the secrets.
	 * @param bool                  $reconnect Whether the store is connected already.
	 */
	private static function render_connect_form( array $kept, bool $reconnect ): void {
		$http_allowed = Connection::http_allowed();
		$backend_url  = Address::backend_url( $kept['backend_url'] ?? '', $http_allowed ) ?? '';
		$site_url     = '' !== ( $kept['site_url'] ?? '' ) ? $kept['site_url'] : untrailingslashit( home_url() );

		printf( '<form method="post" action="%s" class="cobro-inmediato-connect" autocomplete="off">', esc_url( admin_url( 'admin-post.php' ) ) );
		self::action_fields( ConnectionActions::CONNECT );

		echo '<ol class="cobro-inmediato-steps">';

		echo '<li><h3>' . esc_html__( 'Enter what your operator sent you', 'cobro-inmediato' ) . '</h3>';
		echo '<table class="form-table" role="presentation"><tbody>';
		self::field(
			'backend_url',
			__( 'Backend URL', 'cobro-inmediato' ),
			'url',
			$backend_url,
			__( 'The address of the Cobro Inmediato backend, for example https://api.example.com.', 'cobro-inmediato' ),
			'https://'
		);
		self::field(
			'onboarding_code',
			__( 'Onboarding code', 'cobro-inmediato' ),
			'password',
			'',
			__( 'It works once and expires within 72 hours. It starts with st_ and has a dot in the middle.', 'cobro-inmediato' )
		);
		echo '</tbody></table></li>';

		echo '<li><h3>' . esc_html__( 'Save this webhook URL in the Pey portal', 'cobro-inmediato' ) . '</h3>';
		printf(
			'<div class="cobro-inmediato-webhook" data-cobro-webhook data-allow-http="%1$s" data-empty="%2$s">',
			$http_allowed ? '1' : '0',
			esc_attr__( 'Fill in the two fields above to see the URL.', 'cobro-inmediato' )
		);
		printf( '<code id="cobro-inmediato-new-webhook-url" class="cobro-inmediato-webhook-url" aria-live="polite">%s</code> ', esc_html__( 'Fill in the two fields above to see the URL.', 'cobro-inmediato' ) );
		self::copy_button( 'cobro-inmediato-new-webhook-url', true );
		echo '</div>';
		echo '<noscript><p>' . esc_html__( 'The URL is the backend URL followed by /v1/pey/webhooks/ and the part of the onboarding code before the dot.', 'cobro-inmediato' ) . '</p></noscript>';
		echo '<p class="description">' . esc_html__( 'In the Pey portal, open the API key this store will charge with and save this URL as its webhook. Pey then shows the webhook secret, which you need in the next step. Nothing was sent anywhere yet: the URL is worked out in this page.', 'cobro-inmediato' ) . '</p>';
		if ( $reconnect ) {
			echo '<p class="description">' . esc_html__( 'A code issued for this same store gives the URL it already has.', 'cobro-inmediato' ) . '</p>';
		}
		echo '</li>';

		echo '<li><h3>' . esc_html__( 'Enter your Pey credentials', 'cobro-inmediato' ) . '</h3>';
		echo '<table class="form-table" role="presentation"><tbody>';
		self::field(
			'pey_api_key',
			__( 'Pey API key', 'cobro-inmediato' ),
			'password',
			'',
			__( 'It is sent to the backend once and kept there encrypted. WordPress does not store it.', 'cobro-inmediato' )
		);
		self::field(
			'pey_webhook_secret',
			__( 'Pey webhook secret', 'cobro-inmediato' ),
			'password',
			'',
			__( 'The secret Pey showed after you saved the webhook URL. It starts with whsec_.', 'cobro-inmediato' )
		);
		echo '</tbody></table>';

		echo '<details class="cobro-inmediato-details"><summary>' . esc_html__( 'Advanced', 'cobro-inmediato' ) . '</summary>';
		echo '<table class="form-table" role="presentation"><tbody>';
		self::field(
			'site_url',
			__( 'Address of this store', 'cobro-inmediato' ),
			'url',
			$site_url,
			__( 'Where the backend sends its notifications. Change it only if the backend reaches this store at another address.', 'cobro-inmediato' ),
			'',
			false
		);
		echo '</tbody></table></details>';

		printf(
			'<p class="submit"><button type="submit" class="button button-primary">%s</button></p>',
			$reconnect ? esc_html__( 'Connect again', 'cobro-inmediato' ) : esc_html__( 'Connect this store', 'cobro-inmediato' )
		);
		echo '</li></ol></form>';
	}

	/**
	 * The form that replaces the Pey webhook secret at the backend.
	 *
	 * It has no field for a Pey API key, and the backend takes none from a signed request:
	 * the key decides whose account is paid, and it changes only with an onboarding code.
	 */
	private static function render_pey_webhook_secret_form(): void {
		echo '<h2>' . esc_html__( 'Replace the Pey webhook secret', 'cobro-inmediato' ) . '</h2>';
		echo '<p>' . esc_html__( 'After you rotate the webhook secret in the Pey portal, enter the new one here. It is not stored in WordPress and cannot be shown again.', 'cobro-inmediato' ) . '</p>';
		echo '<p>' . esc_html__( 'To charge with another Pey API key, connect this store again with a new onboarding code that your operator issues for it. The key cannot be changed from here, so that a copy of what this site keeps is not enough to change the account your buyers pay into.', 'cobro-inmediato' ) . '</p>';
		printf( '<form method="post" action="%s" autocomplete="off">', esc_url( admin_url( 'admin-post.php' ) ) );
		self::action_fields( ConnectionActions::PEY_WEBHOOK_SECRET );
		echo '<table class="form-table" role="presentation"><tbody>';
		self::field( 'pey_webhook_secret', __( 'New Pey webhook secret', 'cobro-inmediato' ), 'password', '', __( 'It starts with whsec_.', 'cobro-inmediato' ), '', true, 'replace' );
		echo '</tbody></table>';
		printf( '<p class="submit"><button type="submit" class="button">%s</button></p>', esc_html__( 'Replace', 'cobro-inmediato' ) );
		echo '</form>';
	}

	/**
	 * The two hidden fields every form of the page starts with: which action, and its nonce.
	 *
	 * Not `wp_nonce_field()`: the page has several forms, and that prints the same id in each.
	 *
	 * @param string $action The action, which is also what the nonce is for.
	 */
	private static function action_fields( string $action ): void {
		printf(
			'<input type="hidden" name="action" value="%1$s"><input type="hidden" name="_wpnonce" value="%2$s">',
			esc_attr( $action ),
			esc_attr( wp_create_nonce( $action ) )
		);
	}

	/**
	 * One row of a form.
	 *
	 * @param string $name        The field's name.
	 * @param string $label       Its label.
	 * @param string $type        `url` or `password`.
	 * @param string $value       What it starts with. Never a secret.
	 * @param string $description What is written under it.
	 * @param string $placeholder What it shows while empty.
	 * @param bool   $required    Whether the form cannot be sent without it.
	 * @param string $form        Tells apart two forms of the page that have a field of the same name.
	 */
	private static function field( string $name, string $label, string $type, string $value, string $description, string $placeholder = '', bool $required = true, string $form = 'connect' ): void {
		$id = 'cobro-inmediato-' . $form . '-' . str_replace( '_', '-', $name );
		printf(
			'<tr><th scope="row"><label for="%1$s">%2$s</label></th><td><input type="%3$s" id="%1$s" name="%4$s" value="%5$s" class="regular-text code" placeholder="%6$s" autocomplete="off" autocapitalize="off" spellcheck="false" aria-describedby="%1$s-description"%7$s><p class="description" id="%1$s-description">%8$s</p></td></tr>',
			esc_attr( $id ),
			esc_html( $label ),
			esc_attr( $type ),
			esc_attr( $name ),
			esc_attr( $value ),
			esc_attr( $placeholder ),
			$required ? ' required' : '',
			esc_html( $description )
		);
	}

	/**
	 * Opens a row of the table that describes the connection.
	 *
	 * @param string $label What the row holds.
	 */
	private static function row_start( string $label ): void {
		echo '<tr><th scope="row">' . esc_html( $label ) . '</th><td>';
	}

	/**
	 * Closes a row of the table that describes the connection.
	 */
	private static function row_end(): void {
		echo '</td></tr>';
	}

	/**
	 * A button that copies the text of an element.
	 *
	 * @param string $target   The id of the element.
	 * @param bool   $disabled Whether there is nothing to copy yet.
	 */
	private static function copy_button( string $target, bool $disabled = false ): void {
		printf(
			'<button type="button" class="button button-small" data-cobro-copy="%1$s" data-copied="%2$s"%3$s>%4$s</button>',
			esc_attr( $target ),
			esc_attr__( 'Copied', 'cobro-inmediato' ),
			$disabled ? ' disabled' : '',
			esc_html__( 'Copy', 'cobro-inmediato' )
		);
	}

	/**
	 * What to say when the backend could not be asked about this store.
	 *
	 * @param BackendException $error What went wrong.
	 */
	public static function status_problem( BackendException $error ): string {
		if ( BackendException::NOT_AUTHORIZED === $error->error_code || 'forbidden' === $error->error_code ) {
			return __( 'The backend does not accept this store\'s requests. Orders cannot be paid with CoDi until you connect again with a new onboarding code issued for this store.', 'cobro-inmediato' );
		}
		if ( $error->is_temporary() ) {
			return __( 'The backend could not be reached just now. If this goes on, check with your operator.', 'cobro-inmediato' );
		}
		return sprintf(
			/* translators: 1: an error code, 2: an HTTP status. */
			__( 'The backend answered with an error (%1$s, HTTP %2$d).', 'cobro-inmediato' ),
			$error->error_code,
			$error->status
		);
	}
}
