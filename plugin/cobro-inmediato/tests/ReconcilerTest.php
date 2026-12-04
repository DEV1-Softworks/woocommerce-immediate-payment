<?php
/**
 * The store's own look at the orders that still await payment.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Backend\Client;
use CobroInmediato\Backend\RequestSigner;
use CobroInmediato\Connection;
use CobroInmediato\OrderCharges;
use CobroInmediato\Reconciler;
use FakeWordPress;
use PHPUnit\Framework\TestCase;
use WC_Order;
use WP_Error;

final class ReconcilerTest extends TestCase {

	protected function setUp(): void {
		FakeWordPress::reset();
	}

	private static function connect(): void {
		FakeWordPress::$options[ Connection::OPTION ] = array(
			'backend_url'   => 'https://api.example.com',
			'store_id'      => COBRO_INMEDIATO_TEST_STORE_ID,
			'store_secret'  => COBRO_INMEDIATO_TEST_STORE_SECRET,
			'notify_secret' => COBRO_INMEDIATO_TEST_NOTIFY_SECRET,
		);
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

	private static function charge_id( int $order_id ): string {
		return 'ch_' . str_pad( dechex( $order_id ), 32, '0', STR_PAD_LEFT );
	}

	private static function order( int $id, string $payment_method = 'cobro_inmediato' ): WC_Order {
		$order                                       = new WC_Order( id: $id, payment_method: $payment_method );
		$order->meta[ OrderCharges::META_CHARGE_ID ] = self::charge_id( $id );
		return $order;
	}

	private static function backend_says( int $order_id, string $status ): void {
		FakeWordPress::answer(
			200,
			cobro_inmediato_test_charge(
				array(
					'charge_id'      => self::charge_id( $order_id ),
					'order_id'       => (string) $order_id,
					'status'         => $status,
					'qr_string'      => 'pending' === $status ? 'qr' : null,
					'transaction_id' => 'paid' === $status ? '01JE8Q0V7N1M2K3J4H5G6F7D8S' : null,
				)
			)
		);
	}

	// --- A run ---------------------------------------------------------------

	public function test_each_waiting_order_is_read_from_the_backend_and_moved_by_the_answer(): void {
		$orders = array( self::order( 11 ), self::order( 12 ), self::order( 13 ) );
		self::backend_says( 11, 'paid' );
		self::backend_says( 12, 'pending' );
		self::backend_says( 13, 'expired' );

		$checked = Reconciler::check( self::charges(), $orders, time() + 20 );

		self::assertSame( 3, $checked );
		self::assertSame( array( 'processing' ), $orders[0]->transitions );
		self::assertSame( array(), $orders[1]->transitions );
		self::assertSame( array( 'cancelled' ), $orders[2]->transitions );
		foreach ( FakeWordPress::$requests as $request ) {
			self::assertSame( 'GET', $request['args']['method'] );
		}
	}

	public function test_orders_without_a_charge_or_of_another_gateway_are_passed_over(): void {
		$without = new WC_Order( id: 21 );
		$orders  = array( $without, self::order( 22, 'bacs' ), 'not an order', self::order( 23 ) );
		self::backend_says( 23, 'paid' );

		$checked = Reconciler::check( self::charges(), $orders, time() + 20 );

		self::assertSame( 1, $checked );
		self::assertCount( 1, FakeWordPress::$requests );
		self::assertSame( array( 'processing' ), $orders[3]->transitions );
	}

	public function test_a_backend_that_cannot_be_reached_ends_the_run(): void {
		$orders                   = array( self::order( 31 ), self::order( 32 ), self::order( 33 ) );
		FakeWordPress::$answers[] = new WP_Error();

		$checked = Reconciler::check( self::charges(), $orders, time() + 20 );

		self::assertSame( 0, $checked );
		self::assertCount( 1, FakeWordPress::$requests, 'The other orders would fare no better.' );
		self::assertCount( 1, FakeWordPress::$log );
		self::assertStringContainsString( 'order 31', FakeWordPress::$log[0] );
	}

	public function test_one_order_the_backend_does_not_know_does_not_hold_back_the_others(): void {
		$orders = array( self::order( 41 ), self::order( 42 ) );
		FakeWordPress::answer( 404, array( 'error' => array( 'code' => 'not_found' ) ) );
		self::backend_says( 42, 'paid' );

		$checked = Reconciler::check( self::charges(), $orders, time() + 20 );

		self::assertSame( 1, $checked );
		self::assertSame( array(), $orders[0]->transitions );
		self::assertSame( array( 'processing' ), $orders[1]->transitions );
	}

	public function test_a_charge_of_another_order_is_never_applied(): void {
		$orders = array( self::order( 51 ) );
		self::backend_says( 52, 'paid' );

		Reconciler::check( self::charges(), $orders, time() + 20 );

		self::assertSame( array(), $orders[0]->transitions );
	}

	public function test_a_run_stops_when_its_time_is_up(): void {
		$orders = array( self::order( 61 ) );

		self::assertSame( 0, Reconciler::check( self::charges(), $orders, time() - 1 ) );
		self::assertSame( array(), FakeWordPress::$requests );
	}

	public function test_a_run_asks_for_the_oldest_waiting_orders_of_this_gateway(): void {
		self::connect();
		FakeWordPress::$orders = array( 71 => self::order( 71 ) );
		self::backend_says( 71, 'paid' );

		Reconciler::run();

		self::assertSame( array( 'wc-pending', 'wc-failed' ), FakeWordPress::$order_queries[0]['status'] );
		self::assertSame( 'cobro_inmediato', FakeWordPress::$order_queries[0]['payment_method'] );
		self::assertSame( 'ASC', FakeWordPress::$order_queries[0]['order'] );
		self::assertLessThanOrEqual( 100, FakeWordPress::$order_queries[0]['limit'] );
		self::assertSame( array( 'processing' ), FakeWordPress::$orders[71]->transitions );
	}

	public function test_a_store_that_is_not_connected_runs_nothing(): void {
		FakeWordPress::$orders = array( 81 => self::order( 81 ) );

		Reconciler::run();

		self::assertSame( array(), FakeWordPress::$order_queries );
		self::assertSame( array(), FakeWordPress::$requests );
	}

	// --- The schedule --------------------------------------------------------

	public function test_the_run_is_scheduled_once_every_five_minutes(): void {
		Reconciler::schedule();
		$first = FakeWordPress::$cron[ Reconciler::HOOK ];
		Reconciler::schedule();

		self::assertSame( $first, FakeWordPress::$cron[ Reconciler::HOOK ] );
		self::assertSame( Reconciler::INTERVAL, $first['interval'] );
		self::assertSame( 300, Reconciler::add_interval( array() )[ Reconciler::INTERVAL ]['interval'] );
		self::assertArrayHasKey( 'hourly', Reconciler::add_interval( array( 'hourly' => array() ) ) );
	}

	public function test_deactivating_the_plugin_takes_the_run_off_the_schedule(): void {
		Reconciler::schedule();

		Reconciler::unschedule();

		self::assertSame( array(), FakeWordPress::$cron );
	}

	// --- WooCommerce's hold-stock timer --------------------------------------

	public function test_an_order_whose_charge_can_still_be_paid_is_not_cancelled_by_the_stock_timer(): void {
		$order                                        = self::order( 91 );
		$order->meta[ OrderCharges::META_EXPIRES_AT ] = gmdate( 'c', time() + 120 );

		self::assertFalse( Reconciler::spare_from_stock_timer( true, $order ) );
	}

	public function test_the_stock_timer_decides_for_every_other_order(): void {
		$long_gone                                        = self::order( 92 );
		$long_gone->meta[ OrderCharges::META_EXPIRES_AT ] = gmdate( 'c', time() - 7200 );
		$closed                                        = self::order( 93 );
		$closed->meta[ OrderCharges::META_EXPIRES_AT ] = gmdate( 'c', time() + 120 );
		$closed->meta[ OrderCharges::META_APPLIED ]    = 'expired';
		$other_gateway                                 = self::order( 94, 'bacs' );
		$other_gateway->meta[ OrderCharges::META_EXPIRES_AT ] = gmdate( 'c', time() + 120 );

		foreach ( array( $long_gone, $closed, $other_gateway, new WC_Order( id: 95 ), 'not an order' ) as $order ) {
			self::assertTrue( Reconciler::spare_from_stock_timer( true, $order ) );
			self::assertFalse( Reconciler::spare_from_stock_timer( false, $order ) );
		}
	}
}
