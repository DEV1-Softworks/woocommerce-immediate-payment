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
