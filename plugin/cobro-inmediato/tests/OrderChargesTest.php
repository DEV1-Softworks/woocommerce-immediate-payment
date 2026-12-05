<?php
/**
 * One order, one charge, and each final status moves the order once.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Backend\BackendException;
use CobroInmediato\Backend\Charge;
use CobroInmediato\Backend\Client;
use CobroInmediato\Backend\RequestSigner;
use CobroInmediato\OrderCharges;
use FakeWordPress;
use PHPUnit\Framework\Attributes\DataProvider;
use PHPUnit\Framework\TestCase;
use WC_Order;

final class OrderChargesTest extends TestCase {

	private const TRANSACTION = '01JE8Q0V7N1M2K3J4H5G6F7D8S';

	protected function setUp(): void {
		FakeWordPress::reset();
	}

	private static function charges(): OrderCharges {
		return new OrderCharges(
			new Client(
				'https://api.example.com',
				COBRO_INMEDIATO_TEST_STORE_ID,
				new RequestSigner( COBRO_INMEDIATO_TEST_STORE_ID, COBRO_INMEDIATO_TEST_STORE_SECRET )
			)
		);
	}

	/**
	 * @param array<string, mixed> $changes
	 */
	private static function charge( array $changes = array() ): Charge {
		return Charge::from_array( cobro_inmediato_test_charge( $changes ) );
	}

	private static function closed( string $status ): Charge {
		return self::charge(
			array(
				'status'         => $status,
				'qr_string'      => null,
				'closed_at'      => '2026-12-04T18:03:12+00:00',
				'transaction_id' => 'expired' === $status ? null : self::TRANSACTION,
			)
		);
	}

	public function test_asking_for_the_charge_of_an_order_sends_what_identifies_it(): void {
		FakeWordPress::answer( 201, cobro_inmediato_test_charge() );
		$order = new WC_Order();

		$charge = self::charges()->open( $order );

		self::assertSame(
			array(
				'order_id'       => '1001',
				'order_key_hash' => hash( 'sha256', 'wc_order_abcDEF123' ),
				'amount'         => '150.00',
				'concept'        => 'Order 1001',
				'method'         => 'qr',
			),
			json_decode( FakeWordPress::$requests[0]['args']['body'], true )
		);
		self::assertStringNotContainsString( 'wc_order_abcDEF123', FakeWordPress::$requests[0]['args']['body'] );
		self::assertSame( $charge->charge_id, $order->meta[ OrderCharges::META_CHARGE_ID ] );
		self::assertSame( 'pending', $order->meta[ OrderCharges::META_STATUS ] );
		self::assertSame( array(), $order->transitions );
	}

	public function test_the_amount_always_has_two_decimals(): void {
		self::assertSame( '150.00', OrderCharges::amount_of( new WC_Order( total: '150' ) ) );
		self::assertSame( '0.10', OrderCharges::amount_of( new WC_Order( total: '0.1' ) ) );
		self::assertSame( '1234.57', OrderCharges::amount_of( new WC_Order( total: '1234.5678' ) ) );
	}

	/**
	 * @return array<string, array{array<string, mixed>}>
	 */
	public static function charges_of_something_else(): array {
		return array(
			'another order'     => array( array( 'order_id' => '1002' ) ),
			'another order key' => array( array( 'order_key_hash' => str_repeat( 'a', 64 ) ) ),
			'another amount'    => array( array( 'amount' => '15.00' ) ),
		);
	}

	/**
	 * @param array<string, mixed> $changes
	 */
	#[DataProvider( 'charges_of_something_else' )]
	public function test_a_charge_that_is_not_this_orders_is_refused_and_leaves_no_trace( array $changes ): void {
		FakeWordPress::answer( 200, cobro_inmediato_test_charge( array( 'status' => 'paid' ) + $changes ) );
		$order = new WC_Order();

		try {
			self::charges()->open( $order );
			self::fail( 'A charge of something else was accepted.' );
		} catch ( BackendException $error ) {
			self::assertSame( BackendException::INVALID_RESPONSE, $error->error_code );
		}

		self::assertSame( array(), $order->meta );
		self::assertSame( array(), $order->transitions );
	}

	public function test_a_paid_charge_completes_the_order_with_its_transaction(): void {
		$order = new WC_Order();

		self::charges()->apply( $order, self::closed( 'paid' ) );

		self::assertSame( array( 'processing' ), $order->transitions );
		self::assertSame( self::TRANSACTION, $order->transaction_id );
		self::assertSame( 'paid', $order->meta[ OrderCharges::META_APPLIED ] );
	}

	public function test_the_same_final_status_twice_moves_the_order_once(): void {
		$order = new WC_Order();

		self::charges()->apply( $order, self::closed( 'paid' ) );
		$notes = $order->notes;
		self::charges()->apply( $order, self::closed( 'paid' ) );

		self::assertSame( array( 'processing' ), $order->transitions );
		self::assertSame( $notes, $order->notes );
	}

	public function test_an_expired_charge_cancels_the_order(): void {
		$order = new WC_Order();

		self::charges()->apply( $order, self::closed( 'expired' ) );

		self::assertSame( array( 'cancelled' ), $order->transitions );
		self::assertSame( '', $order->transaction_id );
	}

	public function test_a_payment_of_another_amount_puts_the_order_on_hold(): void {
		$order = new WC_Order();

		self::charges()->apply( $order, self::closed( 'amount_mismatch' ) );

		self::assertSame( array( 'on-hold' ), $order->transitions );
		self::assertSame( self::TRANSACTION, $order->transaction_id );
	}

	public function test_a_failed_order_can_still_be_paid(): void {
		$order = new WC_Order( status: 'failed' );

		self::charges()->apply( $order, self::closed( 'paid' ) );

		self::assertSame( array( 'processing' ), $order->transitions );
	}

	/**
	 * @return array<string, array{string, string}>
	 */
	public static function orders_no_longer_waiting(): array {
		return array(
			'paid after the merchant cancelled'     => array( 'cancelled', 'paid' ),
			'paid when already processing'          => array( 'processing', 'paid' ),
			'expired when already completed'        => array( 'completed', 'expired' ),
			'mismatch after the order was refunded' => array( 'refunded', 'amount_mismatch' ),
		);
	}

	#[DataProvider( 'orders_no_longer_waiting' )]
	public function test_an_order_that_is_no_longer_waiting_gets_a_note_and_keeps_its_status( string $order_status, string $charge_status ): void {
		$order = new WC_Order( status: $order_status );

		self::charges()->apply( $order, self::closed( $charge_status ) );
		self::charges()->apply( $order, self::closed( $charge_status ) );

		self::assertSame( array(), $order->transitions );
		self::assertSame( $order_status, $order->get_status() );
		self::assertCount( 1, $order->notes );
	}

	public function test_a_final_status_is_applied_under_the_orders_lock(): void {
		$order = new WC_Order();

		self::charges()->apply( $order, self::closed( 'paid' ) );

		self::assertCount( 2, FakeWordPress::$queries );
		self::assertStringContainsString( 'GET_LOCK', FakeWordPress::$queries[0] );
		self::assertStringContainsString( 'RELEASE_LOCK', FakeWordPress::$queries[1] );
	}

	public function test_an_open_charge_needs_no_lock(): void {
		self::charges()->apply( new WC_Order(), self::charge() );

		self::assertSame( array(), FakeWordPress::$queries );
	}

	public function test_while_another_request_closes_the_order_this_one_changes_nothing(): void {
		FakeWordPress::$locks = array( '0' );
		$order                = new WC_Order();

		self::charges()->apply( $order, self::closed( 'paid' ) );

		self::assertSame( array(), $order->transitions );
		self::assertSame( array(), $order->notes );
		self::assertSame( array(), $order->meta );
		self::assertCount( 1, FakeWordPress::$queries, 'A lock that was not taken must not be released.' );
	}

	public function test_what_another_request_just_applied_is_not_applied_again(): void {
		// This request read the order while it was pending. Meanwhile another one completed it.
		$order                   = new WC_Order();
		$order->meta_in_database = array(
			OrderCharges::META_CHARGE_ID => COBRO_INMEDIATO_TEST_CHARGE_ID,
			OrderCharges::META_APPLIED   => 'paid',
		);

		self::charges()->apply( $order, self::closed( 'paid' ) );

		self::assertSame( array(), $order->transitions );
		self::assertSame( array(), $order->notes );
		self::assertSame( 'paid', $order->meta[ OrderCharges::META_APPLIED ] );
	}

	public function test_an_order_that_already_ended_one_way_is_not_moved_again_by_another(): void {
		$order = new WC_Order();
		self::charges()->apply( $order, self::closed( 'expired' ) );
		// The copy of a request that started earlier still says the order is pending.
		$stale                   = new WC_Order();
		$stale->meta_in_database = $order->meta;

		self::charges()->apply( $stale, self::closed( 'paid' ) );

		self::assertSame( array(), $stale->transitions );
		self::assertCount( 1, $stale->notes );
		self::assertStringContainsString( '"paid"', $stale->notes[0] );
	}

	public function test_the_lock_is_given_back_even_if_closing_the_order_fails(): void {
		$order = new class() extends WC_Order {
			public function payment_complete( string $transaction_id = '' ): bool {
				throw new \RuntimeException( 'An extension broke while the order was completed.' );
			}
		};

		try {
			self::charges()->apply( $order, self::closed( 'paid' ) );
			self::fail( 'The failure was swallowed.' );
		} catch ( \RuntimeException ) {
			self::assertStringContainsString( 'RELEASE_LOCK', FakeWordPress::$queries[1] );
		}
	}

	public function test_paying_another_way_asks_for_the_same_charge_with_that_method(): void {
		$order                                       = new WC_Order();
		$order->meta[ OrderCharges::META_CHARGE_ID ] = COBRO_INMEDIATO_TEST_CHARGE_ID;
		FakeWordPress::answer(
			200,
			cobro_inmediato_test_charge(
				array(
					'method'      => 'push',
					'qr_string'   => null,
					'push_sent'   => true,
					'phone_last4' => '4321',
				)
			)
		);

		$charge = self::charges()->pay_with( $order, 'push', array( 'phone' => '5587654321' ) );

		self::assertStringEndsWith( '/v1/charges/' . COBRO_INMEDIATO_TEST_CHARGE_ID . '/switch-method', FakeWordPress::$requests[0]['url'] );
		self::assertSame(
			array(
				'method' => 'push',
				'phone'  => '5587654321',
			),
			json_decode( FakeWordPress::$requests[0]['args']['body'], true )
		);
		self::assertSame( 'push', $charge->method );
		self::assertSame( array(), $order->transitions );
	}

	public function test_paying_another_way_never_takes_the_charge_of_another_order(): void {
		$order                                       = new WC_Order();
		$order->meta[ OrderCharges::META_CHARGE_ID ] = COBRO_INMEDIATO_TEST_CHARGE_ID;
		FakeWordPress::answer( 200, cobro_inmediato_test_charge( array( 'order_key_hash' => str_repeat( 'a', 64 ) ) ) );

		$this->expectException( BackendException::class );
		self::charges()->pay_with( $order, 'qr' );
	}

	public function test_an_order_without_a_charge_gets_one_when_the_buyer_chooses(): void {
		$order = new WC_Order();
		FakeWordPress::answer( 201, cobro_inmediato_test_charge() );

		self::charges()->pay_with( $order, 'qr' );

		self::assertStringEndsWith( '/v1/charges', FakeWordPress::$requests[0]['url'] );
		self::assertSame( COBRO_INMEDIATO_TEST_CHARGE_ID, $order->meta[ OrderCharges::META_CHARGE_ID ] );
	}

	public function test_a_note_with_the_same_key_is_written_once(): void {
		$order = new WC_Order();

		self::assertTrue( self::charges()->note_once( $order, 'ch_x.extra_payment.A', 'A second payment arrived.' ) );
		self::assertTrue( self::charges()->note_once( $order, 'ch_x.extra_payment.A', 'A second payment arrived.' ) );
		self::assertTrue( self::charges()->note_once( $order, 'ch_x.extra_payment.B', 'And a third.' ) );

		self::assertSame( array( 'A second payment arrived.', 'And a third.' ), $order->notes );
		self::assertSame( array( 'ch_x.extra_payment.A', 'ch_x.extra_payment.B' ), $order->meta[ OrderCharges::META_NOTED ] );
		self::assertSame( array(), $order->transitions );
	}

	public function test_a_note_another_request_just_wrote_is_not_written_again(): void {
		$order                   = new WC_Order();
		$order->meta_in_database = array( OrderCharges::META_NOTED => array( 'ch_x.extra_payment.A' ) );

		self::assertTrue( self::charges()->note_once( $order, 'ch_x.extra_payment.A', 'A second payment arrived.' ) );

		self::assertSame( array(), $order->notes );
	}

	public function test_a_note_is_not_written_while_another_request_holds_the_order(): void {
		FakeWordPress::$locks = array( '0' );
		$order                = new WC_Order();

		self::assertFalse( self::charges()->note_once( $order, 'ch_x.extra_payment.A', 'A second payment arrived.' ) );

		self::assertSame( array(), $order->notes );
		self::assertSame( array(), $order->meta );
	}

	public function test_an_order_remembers_a_limited_number_of_notes(): void {
		$order = new WC_Order();

		foreach ( range( 1, 60 ) as $number ) {
			self::charges()->note_once( $order, 'key-' . $number, 'Note ' . $number );
		}

		self::assertCount( 50, $order->meta[ OrderCharges::META_NOTED ] );
		self::assertContains( 'key-60', $order->meta[ OrderCharges::META_NOTED ] );
		self::assertNotContains( 'key-1', $order->meta[ OrderCharges::META_NOTED ] );
	}

	public function test_an_order_awaits_its_charge_until_the_charge_ends_or_a_while_after_it_ran_out(): void {
		$expires = (int) strtotime( '2026-12-04T18:06:00+00:00' );
		$order   = new WC_Order();
		self::assertFalse( OrderCharges::awaits_its_charge( $order, $expires - 60 ), 'No charge, nothing to wait for.' );

		$order->meta[ OrderCharges::META_CHARGE_ID ]  = COBRO_INMEDIATO_TEST_CHARGE_ID;
		$order->meta[ OrderCharges::META_EXPIRES_AT ] = '2026-12-04T18:06:00+00:00';
		self::assertTrue( OrderCharges::awaits_its_charge( $order, $expires - 60 ) );
		self::assertTrue( OrderCharges::awaits_its_charge( $order, $expires + OrderCharges::GRACE_AFTER_EXPIRY - 1 ) );
		self::assertFalse( OrderCharges::awaits_its_charge( $order, $expires + OrderCharges::GRACE_AFTER_EXPIRY ) );

		$order->meta[ OrderCharges::META_APPLIED ] = 'expired';
		self::assertFalse( OrderCharges::awaits_its_charge( $order, $expires - 60 ) );

		unset( $order->meta[ OrderCharges::META_APPLIED ] );
		$order->meta[ OrderCharges::META_EXPIRES_AT ] = 'not a date';
		self::assertFalse( OrderCharges::awaits_its_charge( $order, $expires - 60 ) );
	}

	public function test_an_open_charge_only_updates_what_the_order_remembers(): void {
		$order = new WC_Order();

		self::charges()->apply(
			$order,
			self::charge(
				array(
					'status'    => 'failed',
					'method'    => null,
					'qr_string' => null,
				)
			)
		);

		self::assertSame( 'failed', $order->meta[ OrderCharges::META_STATUS ] );
		self::assertArrayNotHasKey( OrderCharges::META_APPLIED, $order->meta );
		self::assertSame( array(), $order->transitions );
		self::assertSame( array(), $order->notes );
	}

	public function test_an_order_without_a_charge_has_nothing_to_read(): void {
		self::assertNull( self::charges()->current( new WC_Order() ) );
		self::assertSame( array(), FakeWordPress::$requests );
	}

	public function test_reading_the_charge_again_applies_what_it_became(): void {
		$order                                       = new WC_Order();
		$order->meta[ OrderCharges::META_CHARGE_ID ] = COBRO_INMEDIATO_TEST_CHARGE_ID;
		FakeWordPress::answer(
			200,
			cobro_inmediato_test_charge(
				array(
					'status'    => 'expired',
					'qr_string' => null,
				)
			)
		);

		$charge = self::charges()->current( $order );

		self::assertNotNull( $charge );
		self::assertSame( 'expired', $charge->status );
		self::assertSame( array( 'cancelled' ), $order->transitions );
	}

	public function test_reading_a_charge_that_comes_back_as_another_is_refused(): void {
		$order                                       = new WC_Order();
		$order->meta[ OrderCharges::META_CHARGE_ID ] = COBRO_INMEDIATO_TEST_CHARGE_ID;
		FakeWordPress::answer(
			200,
			cobro_inmediato_test_charge(
				array(
					'charge_id' => 'ch_' . str_repeat( 'f', 32 ),
					'status'    => 'paid',
				)
			)
		);

		$this->expectException( BackendException::class );
		try {
			self::charges()->current( $order );
		} finally {
			self::assertSame( array(), $order->transitions );
		}
	}
}
