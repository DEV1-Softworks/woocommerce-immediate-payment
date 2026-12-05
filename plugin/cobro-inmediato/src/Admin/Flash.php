<?php
/**
 * What an admin action tells the administrator on the next page.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Admin;

defined( 'ABSPATH' ) || exit;

/**
 * A message kept for one user until the page they are sent back to shows it.
 *
 * An admin action answers with a redirect, so that reloading the page does not repeat it.
 * The message waits here for two minutes at most. It is text for a person and never holds
 * a secret or anything that was typed into a credential field.
 */
final class Flash {

	public const SUCCESS = 'success';
	public const ERROR   = 'error';
	public const INFO    = 'info';

	private const SECONDS = 120;

	/**
	 * Leaves a message for the current user.
	 *
	 * @param string                $scope Where it will be shown: `connection`, or `order_<id>`.
	 * @param string                $type  One of the constants of this class.
	 * @param string                $text  The message, not escaped.
	 * @param array<string, string> $keep  Values of the form that are no secret, to fill it in again.
	 */
	public static function leave( string $scope, string $type, string $text, array $keep = array() ): void {
		set_transient(
			self::key( $scope ),
			array(
				'type' => $type,
				'text' => $text,
				'keep' => $keep,
			),
			self::SECONDS
		);
	}

	/**
	 * The message left for the current user, which is then gone.
	 *
	 * @param string $scope Where it is being shown.
	 * @return array{type: string, text: string, keep: array<string, string>}|null
	 */
	public static function take( string $scope ): ?array {
		$key    = self::key( $scope );
		$stored = get_transient( $key );
		if ( ! is_array( $stored ) ) {
			return null;
		}
		delete_transient( $key );
		$type = $stored['type'] ?? null;
		$text = $stored['text'] ?? null;
		if ( ! is_string( $text ) || ! in_array( $type, array( self::SUCCESS, self::ERROR, self::INFO ), true ) ) {
			return null;
		}
		$keep = is_array( $stored['keep'] ?? null ) ? $stored['keep'] : array();
		return array(
			'type' => $type,
			'text' => $text,
			'keep' => array_filter( $keep, 'is_string' ),
		);
	}

	/**
	 * The name of the transient that holds a user's message.
	 *
	 * @param string $scope Where the message is shown.
	 */
	private static function key( string $scope ): string {
		return 'cobro_inmediato_flash_' . get_current_user_id() . '_' . $scope;
	}
}
