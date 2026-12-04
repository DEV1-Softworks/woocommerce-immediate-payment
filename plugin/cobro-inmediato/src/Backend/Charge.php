<?php
/**
 * A charge as the backend shows it to the store.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Backend;

defined( 'ABSPATH' ) || exit;

/**
 * What the buyer owes for one order, and what they can pay it with right now.
 *
 * See docs/charges.md. Built only from an answer of the backend, which is checked first.
 */
final class Charge {

	public const STATUS_PENDING         = 'pending';
	public const STATUS_FAILED          = 'failed';
	public const STATUS_PAID            = 'paid';
	public const STATUS_EXPIRED         = 'expired';
	public const STATUS_AMOUNT_MISMATCH = 'amount_mismatch';

	public const METHOD_QR   = 'qr';
	public const METHOD_PUSH = 'push';
	public const METHOD_LINK = 'link';

	private const STATUSES = array(
		self::STATUS_PENDING,
		self::STATUS_FAILED,
		self::STATUS_PAID,
		self::STATUS_EXPIRED,
		self::STATUS_AMOUNT_MISMATCH,
	);

	private const METHODS = array( self::METHOD_QR, self::METHOD_PUSH, self::METHOD_LINK );

	/**
	 * Constructor.
	 *
	 * @param string      $charge_id        The backend's id of the charge.
	 * @param string      $order_id         The order the charge is for.
	 * @param string      $order_key_hash   SHA-256 of the order key the charge was created with.
	 * @param string      $status           One of the STATUS_ constants.
	 * @param string      $amount           The amount, as text with two decimals.
	 * @param string      $expires_at       When the charge runs out, ISO 8601.
	 * @param string|null $method           The method of the current instrument, if there is one.
	 * @param string|null $qr_string        The text of the QR to show, while it can be paid.
	 * @param string|null $payment_link_url The payment link to open, while it can be paid.
	 * @param bool        $push_sent        Whether a request is waiting on the buyer's phone.
	 * @param string|null $phone_last4      The last four digits of that phone.
	 * @param string|null $failure_method   The method that could not be set up, if one failed.
	 * @param string|null $failure_code     Why it could not be set up.
	 * @param string|null $closed_at        When the charge reached its final status.
	 * @param string|null $transaction_id   Pey's id of the payment that closed the charge.
	 * @param string|null $payable_until    When what the buyer has on screen runs out, ISO 8601. Never after $expires_at.
	 */
	private function __construct(
		public readonly string $charge_id,
		public readonly string $order_id,
		public readonly string $order_key_hash,
		public readonly string $status,
		public readonly string $amount,
		public readonly string $expires_at,
		public readonly ?string $method,
		public readonly ?string $qr_string,
		public readonly ?string $payment_link_url,
		public readonly bool $push_sent,
		public readonly ?string $phone_last4,
		public readonly ?string $failure_method,
		public readonly ?string $failure_code,
		public readonly ?string $closed_at,
		public readonly ?string $transaction_id,
		public readonly ?string $payable_until
	) {
	}

	/**
	 * Builds a charge from the decoded answer of the backend.
	 *
	 * @param array<mixed> $data The decoded JSON object.
	 * @throws BackendException When the answer is not a charge.
	 */
	public static function from_array( array $data ): self {
		$charge_id = self::text( $data, 'charge_id' );
		$status    = self::text( $data, 'status' );
		$amount    = self::text( $data, 'amount' );
		$method    = self::optional_text( $data, 'method' );
		$link      = self::optional_text( $data, 'payment_link_url' );
		$failure   = $data['failure'] ?? array();
		$push_sent = $data['push_sent'] ?? false;
		$is_charge = 1 === preg_match( '/^ch_[0-9a-f]{32}$/', $charge_id )
			&& in_array( $status, self::STATUSES, true )
			&& 1 === preg_match( '/^[0-9]{1,7}\.[0-9]{2}$/', $amount )
			&& ( null === $method || in_array( $method, self::METHODS, true ) )
			&& ( null === $link || str_starts_with( $link, 'https://' ) )
			&& is_array( $failure );
		if ( ! $is_charge ) {
			throw BackendException::invalid_response();
		}

		return new self(
			$charge_id,
			self::text( $data, 'order_id' ),
			self::text( $data, 'order_key_hash' ),
			$status,
			$amount,
			self::text( $data, 'expires_at' ),
			$method,
			self::optional_text( $data, 'qr_string' ),
			$link,
			true === $push_sent,
			self::optional_text( $data, 'phone_last4' ),
			self::optional_text( $failure, 'method' ),
			self::optional_text( $failure, 'code' ),
			self::optional_text( $data, 'closed_at' ),
			self::optional_text( $data, 'transaction_id' ),
			self::optional_text( $data, 'payable_until' )
		);
	}

	/**
	 * Whether the charge can still get a payment or another method.
	 */
	public function is_open(): bool {
		return in_array( $this->status, array( self::STATUS_PENDING, self::STATUS_FAILED ), true );
	}

	/**
	 * A field that must be there, as non-empty text.
	 *
	 * @param array<mixed> $data The decoded JSON object.
	 * @param string       $name The field.
	 * @throws BackendException When it is missing or not text.
	 */
	private static function text( array $data, string $name ): string {
		$value = self::optional_text( $data, $name );
		if ( null === $value ) {
			throw BackendException::invalid_response();
		}
		return $value;
	}

	/**
	 * A field that may be absent or null, as non-empty text.
	 *
	 * @param array<mixed> $data The decoded JSON object.
	 * @param string       $name The field.
	 * @throws BackendException When it is there and is not text.
	 */
	private static function optional_text( array $data, string $name ): ?string {
		$value = $data[ $name ] ?? null;
		if ( null === $value ) {
			return null;
		}
		if ( ! is_string( $value ) || '' === $value || strlen( $value ) > 4096 ) {
			throw BackendException::invalid_response();
		}
		return $value;
	}
}
