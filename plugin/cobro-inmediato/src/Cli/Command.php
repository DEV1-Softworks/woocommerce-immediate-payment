<?php
/**
 * WP-CLI commands of the plugin.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Cli;

use CobroInmediato\Backend\BackendException;
use CobroInmediato\Connection;

defined( 'ABSPATH' ) || exit;

/**
 * Connects this store to a Cobro Inmediato backend and checks the connection.
 */
final class Command {

	/**
	 * Connects the store with an onboarding code.
	 *
	 * The Pey API key and the Pey webhook secret are read from standard input, one per
	 * line and in that order, so that they never show up in the process list or in the
	 * shell history. They are sent to the backend once and are not stored in WordPress.
	 *
	 * ## OPTIONS
	 *
	 * --backend-url=<url>
	 * : The address of the backend.
	 *
	 * --code=<code>
	 * : The onboarding code issued by the backend's operator.
	 *
	 * [--site-url=<url>]
	 * : Where the backend reaches this store. Defaults to the site's home URL.
	 *
	 * ## EXAMPLES
	 *
	 *     $ printf '%s\n%s\n' "$PEY_API_KEY" "$PEY_WEBHOOK_SECRET" | wp cobro-inmediato connect --backend-url=https://api.example.com --code=st_0123...
	 *     Success: Connected as store st_0123456789abcdef01234567.
	 *
	 * @param array<int, string>    $args       Positional arguments: none.
	 * @param array<string, string> $assoc_args Named arguments.
	 */
	public function connect( array $args, array $assoc_args ): void {
		unset( $args );
		$lines = preg_split( '/\R/', trim( (string) stream_get_contents( STDIN ) ) );
		$lines = is_array( $lines ) ? $lines : array();
		if ( 2 !== count( $lines ) ) {
			\WP_CLI::error( 'Give the Pey API key and the Pey webhook secret on standard input, one per line.' );
			return;
		}

		try {
			$connection = Connection::establish(
				(string) ( $assoc_args['backend-url'] ?? '' ),
				(string) ( $assoc_args['code'] ?? '' ),
				$lines[0],
				$lines[1],
				isset( $assoc_args['site-url'] ) ? (string) $assoc_args['site-url'] : null
			);
		} catch ( \InvalidArgumentException $error ) {
			\WP_CLI::error( $error->getMessage() );
			return;
		} catch ( BackendException $error ) {
			\WP_CLI::error( sprintf( 'The backend did not connect the store: %s (HTTP %d).', $error->error_code, $error->status ) );
			return;
		}

		\WP_CLI::success( sprintf( 'Connected as store %s.', $connection->store_id ) );
		\WP_CLI::log( sprintf( 'Pey webhook URL: %s', $connection->pey_webhook_url() ) );
	}

	/**
	 * Checks the connection by asking the backend for this store.
	 *
	 * ## EXAMPLES
	 *
	 *     $ wp cobro-inmediato status
	 *     Success: Store st_0123456789abcdef01234567 is active at https://api.example.com.
	 */
	public function status(): void {
		$connection = Connection::current();
		if ( null === $connection ) {
			\WP_CLI::error( 'This store is not connected.' );
			return;
		}

		try {
			$store = $connection->client()->get_store();
		} catch ( BackendException $error ) {
			\WP_CLI::error( sprintf( 'The backend at %s did not accept this store: %s (HTTP %d).', $connection->backend_url, $error->error_code, $error->status ) );
			return;
		}

		$status = is_string( $store['status'] ?? null ) ? $store['status'] : 'unknown';
		\WP_CLI::success( sprintf( 'Store %s is %s at %s.', $connection->store_id, $status, $connection->backend_url ) );
	}

	/**
	 * Forgets the connection kept in this site's database.
	 *
	 * The store at the backend is not touched: connecting again needs a new onboarding
	 * code issued for the same store.
	 *
	 * ## OPTIONS
	 *
	 * [--yes]
	 * : Do not ask for confirmation.
	 *
	 * @param array<int, string>    $args       Positional arguments: none.
	 * @param array<string, string> $assoc_args Named arguments.
	 */
	public function disconnect( array $args, array $assoc_args ): void {
		unset( $args );
		\WP_CLI::confirm( 'Forget this store\'s connection? Orders cannot be paid with CoDi until it connects again.', $assoc_args );
		Connection::forget();
		\WP_CLI::success( 'The connection was forgotten.' );
	}
}
