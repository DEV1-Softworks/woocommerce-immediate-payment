<?php
/**
 * What the forms of the connection page do.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Admin;

use CobroInmediato\Backend\BackendException;
use CobroInmediato\Connection;

defined( 'ABSPATH' ) || exit;

/**
 * Connects the store, replaces its Pey credentials and disconnects it.
 *
 * Each action checks the capability and its own nonce before it reads anything, leaves a
 * message for the administrator and answers with a redirect to the connection page. The
 * Pey API key and the Pey webhook secret go from the form to `Connection` and nowhere
 * else: not into an option, a transient, a message or a log line.
 */
final class ConnectionActions {

	public const CAPABILITY      = 'manage_woocommerce';
	public const CONNECT         = 'cobro_inmediato_connect';
	public const PEY_CREDENTIALS = 'cobro_inmediato_pey_credentials';
	public const DISCONNECT      = 'cobro_inmediato_disconnect';

	private const SCOPE      = 'connection';
	private const LOG_SOURCE = 'cobro-inmediato';

	/**
	 * Registers the three actions with `admin-post.php`.
	 */
	public static function register(): void {
		add_action( 'admin_post_' . self::CONNECT, array( self::class, 'handle_connect' ) );
		add_action( 'admin_post_' . self::PEY_CREDENTIALS, array( self::class, 'handle_pey_credentials' ) );
		add_action( 'admin_post_' . self::DISCONNECT, array( self::class, 'handle_disconnect' ) );
	}

	/**
	 * The connect form was submitted.
	 */
	public static function handle_connect(): void {
		self::connect();
		self::back();
	}

	/**
	 * The form that replaces the Pey credentials was submitted.
	 */
	public static function handle_pey_credentials(): void {
		self::pey_credentials();
		self::back();
	}

	/**
	 * The disconnect form was submitted.
	 */
	public static function handle_disconnect(): void {
		self::disconnect();
		self::back();
	}

	/**
	 * Connects the store with what the administrator entered.
	 */
	public static function connect(): void {
		self::require_capability();
		check_admin_referer( self::CONNECT );

		$backend_url = isset( $_POST['backend_url'] ) ? sanitize_text_field( wp_unslash( $_POST['backend_url'] ) ) : '';
		$site_url    = isset( $_POST['site_url'] ) ? sanitize_text_field( wp_unslash( $_POST['site_url'] ) ) : '';
		// phpcs:disable WordPress.Security.ValidatedSanitizedInput.InputNotSanitized -- Credentials: sanitize_text_field() would alter some of them. Input::credential() takes each one whole or refuses it.
		$code       = Input::credential( wp_unslash( $_POST['onboarding_code'] ?? '' ) );
		$api_key    = Input::credential( wp_unslash( $_POST['pey_api_key'] ?? '' ) );
		$pey_secret = Input::credential( wp_unslash( $_POST['pey_webhook_secret'] ?? '' ) );
		// phpcs:enable

		// The two addresses are no secret: the form gets them back if this goes wrong.
		$keep = array(
			'backend_url' => $backend_url,
			'site_url'    => $site_url,
		);
		if ( Connection::is_fixed() ) {
			self::say( Flash::ERROR, self::fixed_message() );
			return;
		}
		if ( null === $code || null === $api_key || null === $pey_secret ) {
			self::say( Flash::ERROR, self::not_a_credential_message(), $keep );
			return;
		}

		try {
			Connection::establish( $backend_url, $code, $api_key, $pey_secret, '' !== $site_url ? $site_url : null );
		} catch ( \InvalidArgumentException $error ) {
			self::say( Flash::ERROR, $error->getMessage(), $keep );
			return;
		} catch ( BackendException $error ) {
			self::log( 'connect', $error );
			self::say( Flash::ERROR, self::connect_refusal( $error ), $keep );
			return;
		}
		self::say( Flash::SUCCESS, __( 'The store is connected. Check below that the webhook URL is the one you saved in the Pey portal, then enable the payment method.', 'cobro-inmediato' ) );
	}

	/**
	 * Replaces the Pey credentials the backend keeps for this store.
	 */
	public static function pey_credentials(): void {
		self::require_capability();
		check_admin_referer( self::PEY_CREDENTIALS );

		// phpcs:disable WordPress.Security.ValidatedSanitizedInput.InputNotSanitized -- Credentials: sanitize_text_field() would alter some of them. Input::credential() takes each one whole or refuses it.
		$api_key    = Input::credential( wp_unslash( $_POST['pey_api_key'] ?? '' ) );
		$pey_secret = Input::credential( wp_unslash( $_POST['pey_webhook_secret'] ?? '' ) );
		// phpcs:enable

		$connection = Connection::current();
		if ( null === $connection ) {
			self::say( Flash::ERROR, __( 'This store is not connected.', 'cobro-inmediato' ) );
			return;
		}
		if ( null === $api_key || null === $pey_secret ) {
			self::say( Flash::ERROR, self::not_a_credential_message() );
			return;
		}

		try {
			$connection->replace_pey_credentials( $api_key, $pey_secret );
		} catch ( \InvalidArgumentException $error ) {
			self::say( Flash::ERROR, $error->getMessage() );
			return;
		} catch ( BackendException $error ) {
			self::log( 'replace the Pey credentials', $error );
			self::say( Flash::ERROR, self::replace_refusal( $error ) );
			return;
		}
		self::say( Flash::SUCCESS, __( 'The backend now uses the Pey credentials you entered.', 'cobro-inmediato' ) );
	}

	/**
	 * Forgets the connection kept in this site.
	 */
	public static function disconnect(): void {
		self::require_capability();
		check_admin_referer( self::DISCONNECT );

		if ( Connection::is_fixed() ) {
			self::say( Flash::ERROR, self::fixed_message() );
			return;
		}
		Connection::forget();
		self::say( Flash::INFO, __( 'The connection was forgotten, and the payment method is no longer offered at checkout. The store still exists at the backend: to connect again, ask your operator for a new onboarding code for this store.', 'cobro-inmediato' ) );
	}

	/**
	 * What to tell the administrator when the backend did not connect the store.
	 *
	 * @param BackendException $error What the backend answered.
	 */
	public static function connect_refusal( BackendException $error ): string {
		switch ( $error->error_code ) {
			case 'invalid_onboarding_code':
				return __( 'The backend did not accept the onboarding code. A code works once and expires: ask your operator for a new one.', 'cobro-inmediato' );
			case 'pey_key_rejected':
				return __( 'Pey did not accept the API key. Copy it again from the Pey portal and try once more: your onboarding code is still good.', 'cobro-inmediato' );
			case 'pey_unavailable':
				return __( 'Pey did not answer. Try again in a few minutes: your onboarding code is still good.', 'cobro-inmediato' );
			case 'invalid_request':
				return __( 'The backend did not accept one of the values. The webhook secret is the one Pey shows after you save the webhook URL (it starts with whsec_), and the address of this store must be https.', 'cobro-inmediato' );
		}
		if ( $error->is_temporary() ) {
			return __( 'The backend could not be reached or did not answer in time. Check the backend URL and try again. If the code is then refused, the first attempt did connect the store: ask your operator for a new code for it.', 'cobro-inmediato' );
		}
		return sprintf(
			/* translators: 1: an error code, 2: an HTTP status. */
			__( 'The backend did not connect the store (%1$s, HTTP %2$d). Check the backend URL with your operator.', 'cobro-inmediato' ),
			$error->error_code,
			$error->status
		);
	}

	/**
	 * What to tell the administrator when the backend did not replace the Pey credentials.
	 *
	 * @param BackendException $error What the backend answered.
	 */
	public static function replace_refusal( BackendException $error ): string {
		switch ( $error->error_code ) {
			case 'pey_key_rejected':
				return __( 'Pey did not accept the API key. Nothing was changed.', 'cobro-inmediato' );
			case 'pey_unavailable':
				return __( 'Pey did not answer, so the key could not be checked. Nothing was changed. Try again in a few minutes.', 'cobro-inmediato' );
			case 'invalid_request':
				return __( 'The backend did not accept one of the values. The webhook secret is the one Pey shows for the webhook URL (it starts with whsec_). Nothing was changed.', 'cobro-inmediato' );
			case BackendException::NOT_AUTHORIZED:
			case 'forbidden':
				return __( 'The backend no longer accepts this store. Connect it again with a new onboarding code issued for it.', 'cobro-inmediato' );
		}
		if ( $error->is_temporary() ) {
			return __( 'The backend could not be reached or did not answer in time. Try again, and enter both values again: it is not known whether they were replaced.', 'cobro-inmediato' );
		}
		return sprintf(
			/* translators: 1: an error code, 2: an HTTP status. */
			__( 'The backend did not replace the Pey credentials (%1$s, HTTP %2$d).', 'cobro-inmediato' ),
			$error->error_code,
			$error->status
		);
	}

	/**
	 * Ends the request for a user who may not manage the store.
	 */
	private static function require_capability(): void {
		if ( ! current_user_can( self::CAPABILITY ) ) {
			wp_die( esc_html__( 'You are not allowed to manage this store\'s payments.', 'cobro-inmediato' ), '', array( 'response' => 403 ) );
		}
	}

	/**
	 * Leaves a message for the connection page.
	 *
	 * @param string                $type One of the Flash constants.
	 * @param string                $text The message.
	 * @param array<string, string> $keep Values of the form that are no secret.
	 */
	private static function say( string $type, string $text, array $keep = array() ): void {
		Flash::leave( self::SCOPE, $type, $text, $keep );
	}

	/**
	 * Takes the message left for the connection page.
	 *
	 * @return array{type: string, text: string, keep: array<string, string>}|null
	 */
	public static function said(): ?array {
		return Flash::take( self::SCOPE );
	}

	/**
	 * The message for a store whose connection is written in `wp-config.php`.
	 */
	private static function fixed_message(): string {
		return __( 'This store\'s connection is defined in wp-config.php, so it cannot be changed from here.', 'cobro-inmediato' );
	}

	/**
	 * The message for a value that cannot be a credential.
	 */
	private static function not_a_credential_message(): string {
		return __( 'One of the values has a space, a line break or a character that it cannot have. Paste each one exactly as you copied it.', 'cobro-inmediato' );
	}

	/**
	 * Writes the backend's refusal to WooCommerce's log: its code and status, nothing that was entered.
	 *
	 * @param string           $what  What was being done.
	 * @param BackendException $error What the backend answered.
	 */
	private static function log( string $what, BackendException $error ): void {
		wc_get_logger()->error(
			sprintf( 'Could not %s: the backend answered %d (%s).', $what, $error->status, $error->error_code ),
			array( 'source' => self::LOG_SOURCE )
		);
	}

	/**
	 * Sends the administrator back to the connection page.
	 */
	private static function back(): never {
		wp_safe_redirect( ConnectionPage::url() );
		exit;
	}
}
