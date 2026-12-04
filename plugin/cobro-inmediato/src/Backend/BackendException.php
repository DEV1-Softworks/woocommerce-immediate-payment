<?php
/**
 * A request to the backend that did not end well.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Backend;

defined( 'ABSPATH' ) || exit;

/**
 * Carries the backend's error code and HTTP status, and never a value of the request.
 */
final class BackendException extends \RuntimeException {

	/** The backend could not be reached, or did not answer in time. */
	public const UNREACHABLE = 'unreachable';

	/** The backend answered something this plugin does not understand. */
	public const INVALID_RESPONSE = 'invalid_response';

	/** The backend refused the signature of the request. */
	public const NOT_AUTHORIZED = 'not_authorized';

	/**
	 * Constructor.
	 *
	 * @param string   $error_code  The backend's error code, or one of the constants of this class.
	 * @param int      $status      The HTTP status, or 0 when there was no answer.
	 * @param int|null $retry_after Seconds the backend asked to wait, if it said.
	 */
	public function __construct(
		public readonly string $error_code,
		public readonly int $status = 0,
		public readonly ?int $retry_after = null
	) {
		parent::__construct( sprintf( 'The backend answered %d (%s).', $status, $error_code ) );
	}

	/**
	 * The backend could not be reached, or did not answer in time.
	 */
	public static function unreachable(): self {
		return new self( self::UNREACHABLE );
	}

	/**
	 * The backend answered something this plugin does not understand.
	 *
	 * @param int $status The HTTP status of that answer.
	 */
	public static function invalid_response( int $status = 0 ): self {
		return new self( self::INVALID_RESPONSE, $status );
	}

	/**
	 * The store has no secret the backend would accept.
	 */
	public static function not_authorized(): self {
		return new self( self::NOT_AUTHORIZED );
	}

	/**
	 * Whether trying the same request again later could work.
	 */
	public function is_temporary(): bool {
		return self::UNREACHABLE === $this->error_code || $this->status >= 500 || 429 === $this->status;
	}
}
