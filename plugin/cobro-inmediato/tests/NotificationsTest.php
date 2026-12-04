<?php
/**
 * What a verified notification does to an order: nothing the backend does not confirm.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Backend\Client;
use CobroInmediato\Backend\RequestSigner;
use CobroInmediato\Notifications;
use CobroInmediato\OrderCharges;
use FakeWordPress;
use PHPUnit\Framework\Attributes\DataProvider;
use PHPUnit\Framework\TestCase;
use WC_Order;
use WP_Error;

final class NotificationsTest extends TestCase {

	private const TRANSACTION = '01JE8Q0V7N1M2K3J4H5G6F7D8S';
	private const EXTRA       = '01JE8R4T6Y8U0I2O4P6A8S0D2F';

	private WC_Order $order;

	protected function setUp(): void {
		FakeWordPress::reset();
		$this->order                                       = new WC_Order();
		$this->order->meta[ OrderCharges::META_CHARGE_ID ] = COBRO_INMEDIATO_TEST_CHARGE_ID;
		FakeWordPress::$orders[1001]                       = $this->order;
	}

	private static function notifications(): Notifications {
		return new Notifications(
			new OrderCharges(
				new Client(
					'https://api.example.com',
					COBRO_INMEDIATO_TEST_STORE_ID,
					new RequestSigner( COBRO_INMEDIATO_TEST_STORE_ID, COBRO_INMEDIATO_TEST_STORE_SECRET )
				)
			)
		);
	}

	/**
	 * A notification as docs/notifications.md describes it.
	 *
	 * @param array<string, mixed> $changes
	 * @return array<string, mixed>
	 */
	private static function event( string $type = 'charge.paid', array $changes = array() ): array {
		$status = substr( $type, strlen( 'charge.' ) );
		return $changes + array(
			'type'           => $type,
			'charge_id'      => COBRO_INMEDIATO_TEST_CHARGE_ID,
			'order_id'       => '1001',
			'order_key_hash' => hash( 'sha256', 'wc_order_abcDEF123' ), // gitleaks:allow -- a made-up order key.
			'status'         => $status,
			'amount'         => '150.00',
			'occurred_at'    => '2026-12-04T18:03:12+00:00',
			'payment'        => array(
				'transaction_id' => self::TRANSACTION,
				'amount'         => '150.00',
				'paid_at'        => '2026-12-04T18:03:05+00:00',
				'tracking_key'   => null,
			),
		);
	}

	private static function id( string $suffix = 'paid' ): string {
		return COBRO_INMEDIATO_TEST_CHARGE_ID . '.' . $suffix;
	}

	/**
	 * What the backend answers when the store asks for the charge.
	 *
	 * @param array<string, mixed> $changes
	 */
	private static function backend_says( string $status, array $changes = array() ): void {
		$closed = 'pending' === $status ? array() : array(
			'qr_string'      => null,
			'closed_at'      => '2026-12-04T18:03:12+00:00',
			'transaction_id' => 'expired' === $status ? null : self::TRANSACTION,
		);
		FakeWordPress::answer( 200, cobro_inmediato_test_charge( $changes + array( 'status' => $status ) + $closed ) );
	}

	// --- Confirmed with the backend ------------------------------------------

	public function test_a_paid_notification_completes_the_order_once_the_backend_says_so_itself(): void {
		self::backend_says( 'paid' );

		$outcome = self::notifications()->take( self::id(), self::event() );

		self::assertSame( Notifications::DONE, $outcome );
		self::assertSame( array( 'processing' ), $this->order->transitions );
		self::assertSame( self::TRANSACTION, $this->order->transaction_id );
		self::assertCount( 1, FakeWordPress::$requests );
		self::assertSame( 'GET', FakeWordPress::$requests[0]['args']['method'] );
		self::assertStringEndsWith( '/v1/charges/' . COBRO_INMEDIATO_TEST_CHARGE_ID, FakeWordPress::$requests[0]['url'] );
		self::assertLessThan( 8, FakeWordPress::$requests[0]['args']['timeout'], 'The backend waits 8 seconds for the answer.' );
	}

	public function test_a_notification_alone_never_pays_an_order(): void {
		// Signed, well formed, and false: the backend still holds the charge as pending.
		self::backend_says( 'pending' );

		$outcome = self::notifications()->take( self::id(), self::event() );

		self::assertSame( Notifications::LATER, $outcome );
		self::assertSame( array(), $this->order->transitions );
		self::assertSame( 'pending', $this->order->get_status() );
		self::assertArrayNotHasKey( OrderCharges::META_APPLIED, $this->order->meta );
	}

	public function test_the_order_moves_by_what_the_backend_answers_not_by_what_the_notification_says(): void {
		// The notification says paid; the charge really expired.
		self::backend_says( 'expired' );

		$outcome = self::notifications()->take( self::id(), self::event() );

		self::assertSame( Notifications::LATER, $outcome );
		self::assertSame( array( 'cancelled' ), $this->order->transitions );
		self::assertSame( '', $this->order->transaction_id );
	}

	public function test_nothing_of_the_notification_s_payment_reaches_the_order(): void {
		self::backend_says( 'paid' );
		$event                              = self::event();
		$event['payment']['transaction_id'] = 'FORGED-TRANSACTION';
		$event['amount']                    = '1.00';

		self::notifications()->take( self::id(), $event );

		self::assertSame( self::TRANSACTION, $this->order->transaction_id );
		self::assertStringNotContainsString( 'FORGED', (string) json_encode( array( $this->order->meta, $this->order->notes ) ) );
	}

	public function test_a_backend_that_cannot_be_reached_leaves_the_order_alone_and_asks_for_another_delivery(): void {
		FakeWordPress::$answers[] = new WP_Error();

		$outcome = self::notifications()->take( self::id(), self::event() );

		self::assertSame( Notifications::LATER, $outcome );
		self::assertSame( array(), $this->order->transitions );
		self::assertCount( 1, FakeWordPress::$log );
		self::assertStringContainsString( 'order 1001', FakeWordPress::$log[0] );
		self::assertStringNotContainsString( 'wc_order_', FakeWordPress::$log[0] );
	}

	public function test_the_same_notification_twice_changes_the_order_once(): void {
		self::backend_says( 'paid' );
		self::backend_says( 'paid' );

		$first  = self::notifications()->take( self::id(), self::event() );
		$notes  = $this->order->notes;
		$second = self::notifications()->take( self::id(), self::event() );

		self::assertSame( array( Notifications::DONE, Notifications::DONE ), array( $first, $second ) );
		self::assertSame( array( 'processing' ), $this->order->transitions );
		self::assertSame( $notes, $this->order->notes );
	}

	public function test_an_expired_notification_cancels_the_order(): void {
		self::backend_says( 'expired' );

		$outcome = self::notifications()->take( self::id( 'expired' ), self::event( 'charge.expired', array( 'payment' => null ) ) );

		self::assertSame( Notifications::DONE, $outcome );
		self::assertSame( array( 'cancelled' ), $this->order->transitions );
		self::assertCount( 1, $this->order->notes );
	}

	public function test_a_charge_closed_without_asking_pey_tells_the_merchant_to_check_once(): void {
		self::backend_says( 'expired' );
		self::backend_says( 'expired' );
		$event = self::event( 'charge.expired', array( 'reason' => 'unverified' ) );

		self::notifications()->take( self::id( 'expired' ), $event );
		self::notifications()->take( self::id( 'expired' ), $event );

		self::assertSame( array( 'cancelled' ), $this->order->transitions );
		self::assertCount( 2, $this->order->notes );
		self::assertStringContainsString( 'Check your Pey account', $this->order->notes[1] );
	}

	public function test_a_payment_of_another_amount_puts_the_order_on_hold(): void {
		self::backend_says( 'amount_mismatch' );

		$outcome = self::notifications()->take( self::id( 'amount_mismatch' ), self::event( 'charge.amount_mismatch' ) );

		self::assertSame( Notifications::DONE, $outcome );
		self::assertSame( array( 'on-hold' ), $this->order->transitions );
	}

	// --- Extra payments ------------------------------------------------------

	/**
	 * @return array<string, mixed>
	 */
	private static function extra_payment( string $reason = 'duplicate' ): array {
		return self::event(
			'charge.extra_payment',
			array(
				'status'  => 'paid',
				'reason'  => $reason,
				'payment' => array(
					'transaction_id' => self::EXTRA,
					'amount'         => '150.00',
					'paid_at'        => null,
					'tracking_key'   => null,
				),
			)
		);
	}

	public function test_an_extra_payment_adds_a_note_and_never_changes_the_order_s_status(): void {
		$this->order                                       = new WC_Order( status: 'completed' );
		$this->order->meta[ OrderCharges::META_CHARGE_ID ] = COBRO_INMEDIATO_TEST_CHARGE_ID;
		$this->order->meta[ OrderCharges::META_APPLIED ]   = 'paid';
		FakeWordPress::$orders[1001]                       = $this->order;
		self::backend_says( 'paid' );

		$outcome = self::notifications()->take( self::id( 'extra_payment.' . self::EXTRA ), self::extra_payment() );

		self::assertSame( Notifications::DONE, $outcome );
		self::assertSame( array(), $this->order->transitions );
		self::assertSame( 'completed', $this->order->get_status() );
		self::assertCount( 1, $this->order->notes );
		self::assertStringContainsString( 'second payment of $150.00', $this->order->notes[0] );
		self::assertStringContainsString( self::EXTRA, $this->order->notes[0] );
	}

	public function test_the_same_extra_payment_is_noted_once_and_another_one_again(): void {
		$this->order->meta[ OrderCharges::META_APPLIED ] = 'paid';
		$this->order->update_status( 'processing' );
		$this->order->notes                 = array();
		$other                              = self::extra_payment();
		$other['payment']['transaction_id'] = '01JE8S0000000000000000000X';
		foreach ( range( 1, 3 ) as $delivery ) {
			self::backend_says( 'paid' );
		}

		self::notifications()->take( self::id( 'extra_payment.' . self::EXTRA ), self::extra_payment() );
		self::notifications()->take( self::id( 'extra_payment.' . self::EXTRA ), self::extra_payment() );
		self::notifications()->take( self::id( 'extra_payment.01JE8S0000000000000000000X' ), $other );

		self::assertCount( 2, $this->order->notes );
	}

	public function test_a_payment_after_expiry_says_so(): void {
		self::backend_says( 'expired' );

		self::notifications()->take( self::id( 'extra_payment.' . self::EXTRA ), self::extra_payment( 'late' ) );

		self::assertSame( array( 'cancelled' ), $this->order->transitions, 'The charge expired: that is applied; the late payment never revives the order.' );
		self::assertStringContainsString( 'after this charge had expired', $this->order->notes[1] );
	}

	public function test_an_extra_payment_that_cannot_be_noted_now_is_asked_for_again(): void {
		$this->order->meta[ OrderCharges::META_APPLIED ] = 'paid';
		self::backend_says( 'paid' );
		// The first lock is taken to see that the final status was applied before; the note's is not.
		FakeWordPress::$locks = array( '1', '0' );

		$outcome = self::notifications()->take( self::id( 'extra_payment.' . self::EXTRA ), self::extra_payment() );

		self::assertSame( Notifications::LATER, $outcome );
	}

	/**
	 * @return array<string, array{mixed}>
	 */
	public static function payments_that_are_not(): array {
		return array(
			'no payment'               => array( null ),
			'a transaction with html'  => array(
				array(
					'transaction_id' => '<script>alert(1)</script>',
					'amount'         => '150.00',
				),
			),
			'an amount that is no sum' => array(
				array(
					'transaction_id' => self::EXTRA,
					'amount'         => '150.00<b>',
				),
			),
			'an amount as a number'    => array(
				array(
					'transaction_id' => self::EXTRA,
					'amount'         => 150,
				),
			),
		);
	}

	#[DataProvider( 'payments_that_are_not' )]
	public function test_an_extra_payment_is_only_noted_with_a_plain_transaction_and_amount( mixed $payment ): void {
		self::backend_says( 'paid' );
		$event            = self::extra_payment();
		$event['payment'] = $payment;

		$outcome = self::notifications()->take( self::id( 'extra_payment.' . self::EXTRA ), $event );

		self::assertSame( Notifications::MALFORMED, $outcome );
		self::assertStringNotContainsString( 'script', (string) json_encode( $this->order->notes ) );
	}

	// --- About nothing this store has ----------------------------------------

	/**
	 * @return array<string, array{array<string, mixed>}>
	 */
	public static function notifications_about_something_else(): array {
		return array(
			'an order that does not exist' => array( array( 'order_id' => '4040' ) ),
			'an order of another gateway'  => array( array( 'order_id' => '2002' ) ),
			'an order with another charge' => array( array( 'order_id' => '3003' ) ),
			'another order key'            => array( array( 'order_key_hash' => str_repeat( 'a', 64 ) ) ),
			'an order id that is not one'  => array( array( 'order_id' => '1001 OR 1=1' ) ),
			'an order id with a zero'      => array( array( 'order_id' => '01001' ) ),
		);
	}

	/**
	 * @param array<string, mixed> $changes
	 */
	#[DataProvider( 'notifications_about_something_else' )]
	public function test_a_notification_that_matches_no_order_is_dropped_without_asking_the_backend( array $changes ): void {
		FakeWordPress::$orders[2002]                                       = new WC_Order( id: 2002, payment_method: 'bacs' );
		FakeWordPress::$orders[2002]->meta[ OrderCharges::META_CHARGE_ID ] = COBRO_INMEDIATO_TEST_CHARGE_ID;
		FakeWordPress::$orders[3003]                                       = new WC_Order( id: 3003 );
		FakeWordPress::$orders[3003]->meta[ OrderCharges::META_CHARGE_ID ] = 'ch_' . str_repeat( 'f', 32 );

		$outcome = self::notifications()->take( self::id(), self::event( 'charge.paid', $changes ) );

		self::assertSame( Notifications::IGNORED, $outcome );
		self::assertSame( array(), FakeWordPress::$requests );
		foreach ( FakeWordPress::$orders as $order ) {
			self::assertSame( array(), $order->transitions );
		}
	}

	public function test_a_kind_of_notification_this_version_does_not_know_is_dropped(): void {
		$outcome = self::notifications()->take( self::id( 'refunded' ), self::event( 'charge.refunded' ) );

		self::assertSame( Notifications::IGNORED, $outcome );
		self::assertSame( array(), FakeWordPress::$requests );
	}

	/**
	 * @return array<string, array{string, array<string, mixed>}>
	 */
	public static function notifications_that_are_not(): array {
		$paid = self::id();
		return array(
			'no type'                         => array( $paid, array( 'type' => null ) ),
			'a type that is not text'         => array( $paid, array( 'type' => array( 'charge.paid' ) ) ),
			'no charge'                       => array( $paid, array( 'charge_id' => null ) ),
			'a charge id that is not one'     => array( $paid, array( 'charge_id' => 'ch_../../stores' ) ),
			'no order'                        => array( $paid, array( 'order_id' => null ) ),
			'an order id as a number'         => array( $paid, array( 'order_id' => 1001 ) ),
			'no order key hash'               => array( $paid, array( 'order_key_hash' => null ) ),
			'an id that is of another charge' => array( 'ch_' . str_repeat( 'b', 32 ) . '.paid', array() ),
		);
	}

	/**
	 * @param array<string, mixed> $changes
	 */
	#[DataProvider( 'notifications_that_are_not' )]
	public function test_what_is_not_a_notification_of_the_contract_is_refused_before_anything_happens( string $id, array $changes ): void {
		$event = array_filter( $changes + self::event(), static fn ( mixed $value ): bool => null !== $value );

		$outcome = self::notifications()->take( $id, $event );

		self::assertSame( Notifications::MALFORMED, $outcome );
		self::assertSame( array(), FakeWordPress::$requests );
		self::assertSame( array(), $this->order->transitions );
	}
}
