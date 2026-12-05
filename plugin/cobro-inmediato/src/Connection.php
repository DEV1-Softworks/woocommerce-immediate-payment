<?php
/**
 * The store's connection to its backend.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato;

use CobroInmediato\Backend\Address;
use CobroInmediato\Backend\BackendException;
use CobroInmediato\Backend\Client;
use CobroInmediato\Backend\RequestSigner;

defined( 'ABSPATH' ) || exit;

/**
 * Where the backend is, which store this is there, and the two secrets they share.
 *
 * `store_secret` signs this store's requests and `notify_secret` verifies the backend's
 * notifications. Each of the four values comes from a `wp-config.php` constant when it
 * is defined (COBRO_INMEDIATO_BACKEND_URL, _STORE_ID, _STORE_SECRET, _NOTIFY_SECRET) and
 * otherwise from one option that is never autoloaded. The Pey API key and the Pey webhook
 * secret are not here or anywhere else in WordPress: they pass through `establish()`, and
 * a rotated webhook secret through `replace_pey_webhook_secret()`, on their way out.
 */
final class Connection {

	public const OPTION = 'cobro_inmediato_connection';

	private const CONSTANTS = array(
		'backend_url'   => 'COBRO_INMEDIATO_BACKEND_URL',
		'store_id'      => 'COBRO_INMEDIATO_STORE_ID',
		'store_secret'  => 'COBRO_INMEDIATO_STORE_SECRET',
		'notify_secret' => 'COBRO_INMEDIATO_NOTIFY_SECRET',
	);

	/**
	 * Constructor.
	 *
	 * @param string $backend_url   The backend's origin.
	 * @param string $store_id      The store's id at the backend.
	 * @param string $store_secret  Signs the store's requests.
	 * @param string $notify_secret Verifies the backend's notifications.
	 */
	private function __construct(
		public readonly string $backend_url,
		public readonly string $store_id,
		#[\SensitiveParameter]
		private readonly string $store_secret,
		#[\SensitiveParameter]
		private readonly string $notify_secret
	) {
	}

	/**
	 * The connection of this store, or null when it is not connected.
	 */
	public static function current(): ?self {
		$stored = get_option( self::OPTION, array() );
		$stored = is_array( $stored ) ? $stored : array();
		$values = array();
		foreach ( self::CONSTANTS as $name => $constant ) {
			$value = defined( $constant ) ? constant( $constant ) : ( $stored[ $name ] ?? '' );
			if ( ! is_string( $value ) || '' === $value ) {
				return null;
			}
			$values[ $name ] = $value;
		}

		$backend_url = Address::backend_url( $values['backend_url'], self::http_allowed() );
		if ( null === $backend_url || ! Address::is_store_id( $values['store_id'] ) ) {
			return null;
		}
		return new self( $backend_url, $values['store_id'], $values['store_secret'], $values['notify_secret'] );
	}

	/**
	 * Connects this store to a backend and keeps what the backend answers.
	 *
	 * One request carries the onboarding code and both Pey credentials. Whatever happens,
	 * the Pey credentials are not stored.
	 *
	 * A store whose connection is written in `wp-config.php` is refused before anything is
	 * sent: the backend would issue new secrets and retire the ones in the file, which
	 * this code cannot rewrite, and the store would be locked out.
	 *
	 * @param string      $backend_url        The backend's address.
	 * @param string      $onboarding_code    The code the backend's operator issued.
	 * @param string      $pey_api_key        The merchant's Pey API key.
	 * @param string      $pey_webhook_secret The secret Pey revealed for the webhook URL.
	 * @param string|null $site_url           Where the backend reaches this store. The home URL when omitted.
	 * @throws \InvalidArgumentException When a value cannot be what it should; the message says which, never the value.
	 * @throws BackendException          When the backend refuses or cannot be reached.
	 */
	public static function establish(
		string $backend_url,
		#[\SensitiveParameter] string $onboarding_code,
		#[\SensitiveParameter] string $pey_api_key,
		#[\SensitiveParameter] string $pey_webhook_secret,
		?string $site_url = null
	): self {
		if ( self::is_fixed() ) {
			throw new \InvalidArgumentException( esc_html__( 'This store\'s connection is defined in wp-config.php. Remove the four COBRO_INMEDIATO_ constants from that file before connecting: a new connection issues new secrets, and the file would keep the old ones.', 'cobro-inmediato' ) );
		}
		$origin   = Address::backend_url( $backend_url, self::http_allowed() );
		$store_id = Address::store_id_of_code( trim( $onboarding_code ) );
		if ( null === $origin ) {
			throw new \InvalidArgumentException( esc_html__( 'The backend URL must be an https address with nothing after the host.', 'cobro-inmediato' ) );
		}
		if ( null === $store_id ) {
			throw new \InvalidArgumentException( esc_html__( 'The onboarding code is incomplete. Paste it exactly as you received it.', 'cobro-inmediato' ) );
		}
		$pey_api_key        = trim( $pey_api_key );
		$pey_webhook_secret = trim( $pey_webhook_secret );
		if ( '' === $pey_api_key || '' === $pey_webhook_secret ) {
			throw new \InvalidArgumentException( esc_html__( 'The Pey API key and the Pey webhook secret are both required.', 'cobro-inmediato' ) );
		}

		$answer = Client::connect(
			$origin,
			array(
				'onboarding_code'    => trim( $onboarding_code ),
				'pey_api_key'        => $pey_api_key,
				'pey_webhook_secret' => $pey_webhook_secret,
				'site_url'           => untrailingslashit( $site_url ?? home_url() ),
			)
		);

		$store_secret  = $answer['store_secret'] ?? null;
		$notify_secret = $answer['notify_secret'] ?? null;
		if ( ( $answer['store_id'] ?? null ) !== $store_id || ! self::is_secret( $store_secret ) || ! self::is_secret( $notify_secret ) ) {
			throw BackendException::invalid_response();
		}

		update_option(
			self::OPTION,
			array(
				'backend_url'   => $origin,
				'store_id'      => $store_id,
				'store_secret'  => $store_secret,
				'notify_secret' => $notify_secret,
				'connected_at'  => gmdate( 'c' ),
			),
			false
		);
		return new self( $origin, $store_id, $store_secret, $notify_secret );
	}

	/**
	 * Replaces the Pey webhook secret the backend keeps for this store, after the merchant
	 * rotated it in the Pey portal. Like `establish()`, it stores nothing.
	 *
	 * The Pey API key cannot be replaced this way: the secrets this site keeps must not be
	 * enough to change the account its buyers pay into. That takes `establish()` with a
	 * new onboarding code issued for the store.
	 *
	 * @param string $pey_webhook_secret The new Pey webhook secret.
	 * @throws \InvalidArgumentException When it is empty.
	 * @throws BackendException          When the backend refuses or cannot be reached.
	 */
	public function replace_pey_webhook_secret( #[\SensitiveParameter] string $pey_webhook_secret ): void {
		$this->client()->replace_pey_webhook_secret( self::entered_webhook_secret( $pey_webhook_secret ) );
	}

	/**
	 * The Pey webhook secret that was entered, without the spaces around it.
	 *
	 * @param string $pey_webhook_secret What was entered.
	 * @throws \InvalidArgumentException When nothing was.
	 */
	private static function entered_webhook_secret( #[\SensitiveParameter] string $pey_webhook_secret ): string {
		$pey_webhook_secret = trim( $pey_webhook_secret );
		if ( '' === $pey_webhook_secret ) {
			throw new \InvalidArgumentException( esc_html__( 'Enter the new Pey webhook secret.', 'cobro-inmediato' ) );
		}
		return $pey_webhook_secret;
	}

	/**
	 * Whether `wp-config.php` defines any part of the connection. Then the settings page
	 * can neither connect nor disconnect the store: the file decides.
	 */
	public static function is_fixed(): bool {
		foreach ( self::CONSTANTS as $constant ) {
			if ( defined( $constant ) ) {
				return true;
			}
		}
		return false;
	}

	/**
	 * When the connection kept in the database was made, in seconds since the epoch, if known.
	 */
	public static function connected_at(): ?int {
		$stored = get_option( self::OPTION, array() );
		$when   = is_array( $stored ) && is_string( $stored['connected_at'] ?? null ) ? strtotime( $stored['connected_at'] ) : false;
		return false === $when ? null : $when;
	}

	/**
	 * Forgets the connection kept in the database. The store at the backend is untouched.
	 */
	public static function forget(): void {
		delete_option( self::OPTION );
	}

	/**
	 * A client that signs with this store's secret.
	 */
	public function client(): Client {
		return new Client( $this->backend_url, $this->store_id, new RequestSigner( $this->store_id, $this->store_secret ) );
	}

	/**
	 * The secret the backend signs its notifications with.
	 */
	public function notify_secret(): string {
		return $this->notify_secret;
	}

	/**
	 * The URL to save in the Pey portal as the webhook of the store's API key.
	 */
	public function pey_webhook_url(): string {
		return Address::pey_webhook_url( $this->backend_url, $this->store_id );
	}

	/**
	 * Whether a backend on plain http is acceptable: only on a development site.
	 */
	public static function http_allowed(): bool {
		return in_array( wp_get_environment_type(), array( 'local', 'development' ), true );
	}

	/**
	 * Whether a value has the shape of a secret the backend issues.
	 *
	 * @param mixed $value The candidate.
	 * @phpstan-assert-if-true string $value
	 */
	private static function is_secret( #[\SensitiveParameter] mixed $value ): bool {
		return is_string( $value ) && 1 === preg_match( '/^whsec_[A-Za-z0-9+\/]{16,128}={0,2}$/', $value );
	}
}
