<?php
/**
 * The charge of an order as the merchant sees it, and asking the backend about it by hand.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Admin\Flash;
use CobroInmediato\Admin\OrderMetaBox;
use CobroInmediato\Connection;
use CobroInmediato\OrderCharges;
use FakeDeath;
use FakeWordPress;
use PHPUnit\Framework\TestCase;
use WC_Order;
use WP_Error;

final class OrderMetaBoxTest extends TestCase {

	private const NOW = 1796407200; // 2026-12-04T18:00:00Z.

	protected function setUp(): void {
		FakeWordPress::reset();
		FakeWordPress::$options['date_format']        = 'Y-m-d';
		FakeWordPress::$options['time_format']        = 'H:i';
		FakeWordPress::$options[ Connection::OPTION ] = array(
			'backend_url'   => 'https://api.example.com',
			'store_id'      => COBRO_INMEDIATO_TEST_STORE_ID,
			'store_secret'  => COBRO_INMEDIATO_TEST_STORE_SECRET,
			'notify_secret' => COBRO_INMEDIATO_TEST_NOTIFY_SECRET,
		);
		$_GET = array();
	}

	protected function tearDown(): void {
		$_GET = array();
	}

	private static function order( string $payment_method = 'cobro_inmediato' ): WC_Order {
		$order                                        = new WC_Order( payment_method: $payment_method );
		$order->meta[ OrderCharges::META_CHARGE_ID ]  = COBRO_INMEDIATO_TEST_CHARGE_ID;
		$order->meta[ OrderCharges::META_STATUS ]     = 'pending';
		$order->meta[ OrderCharges::META_EXPIRES_AT ] = '2026-12-04T18:06:00+00:00';
		FakeWordPress::$orders[ $order->get_id() ]    = $order;
		$_GET['order_id']                             = (string) $order->get_id();
		return $order;
	}

	public function test_an_order_without_a_charge_has_nothing_to_show(): void {
		self::assertNull( OrderMetaBox::facts( new WC_Order(), self::NOW ) );
	}

	public function test_a_charge_that_awaits_payment_shows_until_when_and_can_be_checked(): void {
		$facts = OrderMetaBox::facts( self::order(), self::NOW );

		self::assertSame(
			array(
				'headline'  => 'Waiting for the payment.',
				'rows'      => array(
					'Charge'            => COBRO_INMEDIATO_TEST_CHARGE_ID,
					'Can be paid until' => '2026-12-04 18:06',
				),
				'can_check' => true,
			),
			$facts
		);
	}

	public function test_a_charge_whose_time_ran_out_but_is_not_closed_yet_says_so(): void {
		$facts = OrderMetaBox::facts( self::order(), self::NOW + 600 );

		self::assertSame( array( 'Charge', 'Could be paid until' ), array_keys( $facts['rows'] ?? array() ) );
		self::assertTrue( $facts['can_check'] ?? null );
	}

	public function test_a_paid_order_shows_the_transaction_and_has_nothing_left_to_check(): void {
		$order                                     = self::order();
		$order->meta[ OrderCharges::META_APPLIED ] = 'paid';
		$order->transaction_id                     = '01JE8Q0V7N1M2K3J4H5G6F7D8S';

		$facts = OrderMetaBox::facts( $order, self::NOW );

		self::assertSame( 'Paid. Pey confirmed the payment.', $facts['headline'] ?? null );
		self::assertSame(
			array(
				'Charge'          => COBRO_INMEDIATO_TEST_CHARGE_ID,
				'Pey transaction' => '01JE8Q0V7N1M2K3J4H5G6F7D8S',
			),
			$facts['rows'] ?? null
		);
		self::assertFalse( $facts['can_check'] ?? null );
	}

	public function test_what_was_applied_to_the_order_wins_over_what_was_last_seen(): void {
		$order                                     = self::order();
		$order->meta[ OrderCharges::META_APPLIED ] = 'expired';

		self::assertSame( 'Expired with no payment.', OrderMetaBox::facts( $order, self::NOW )['headline'] ?? null );
	}

	public function test_every_status_has_its_words_and_an_unknown_one_is_not_printed(): void {
		$headlines = array_map( array( OrderMetaBox::class, 'headline' ), array( 'pending', 'failed', 'paid', 'expired', 'amount_mismatch', '<b>new</b>' ) );

		self::assertCount( 6, array_unique( $headlines ) );
		self::assertSame( 'Not known yet.', $headlines[5] );
	}

	public function test_checking_asks_for_the_capability_and_then_the_nonce(): void {
		self::order();
		FakeWordPress::answer( 200, cobro_inmediato_test_charge() );

		OrderMetaBox::check();

		self::assertSame( array( 'can:manage_woocommerce', 'nonce:' . OrderMetaBox::ACTION ), array_slice( FakeWordPress::$checked, 0, 2 ) );
	}

	public function test_a_user_who_may_not_manage_the_store_checks_nothing(): void {
		$order              = self::order();
		FakeWordPress::$can = false;

		try {
			OrderMetaBox::check();
			self::fail( 'The check went on.' );
		} catch ( FakeDeath $death ) {
			self::assertSame( 403, $death->getCode() );
		}

		self::assertSame( array(), FakeWordPress::$requests );
		self::assertSame( 0, $order->saves );
	}

	public function test_a_link_without_a_valid_nonce_checks_nothing(): void {
		$order                      = self::order();
		FakeWordPress::$nonce_valid = false;

		try {
			OrderMetaBox::check();
			self::fail( 'The check went on.' );
		} catch ( FakeDeath $death ) {
			self::assertSame( 403, $death->getCode() );
		}

		self::assertSame( array(), FakeWordPress::$requests );
		self::assertSame( 0, $order->saves );
	}

	public function test_an_order_of_another_payment_method_is_not_asked_about(): void {
		self::order( 'bacs' );

		try {
			OrderMetaBox::check();
			self::fail( 'The check went on.' );
		} catch ( FakeDeath $death ) {
			self::assertSame( 404, $death->getCode() );
		}

		self::assertSame( array(), FakeWordPress::$requests );
	}

	public function test_an_order_that_does_not_exist_is_not_asked_about(): void {
		$_GET['order_id'] = '424242';

		$this->expectException( FakeDeath::class );
		$this->expectExceptionCode( 404 );

		OrderMetaBox::check();
	}

	public function test_a_paid_charge_completes_the_order_and_sends_the_merchant_back_to_it(): void {
		$order = self::order();
		FakeWordPress::answer(
			200,
			cobro_inmediato_test_charge(
				array(
					'status'         => 'paid',
					'qr_string'      => null,
					'transaction_id' => '01JE8Q0V7N1M2K3J4H5G6F7D8S',
				)
			)
		);

		$back = OrderMetaBox::check();

		self::assertSame( $order->get_edit_order_url(), $back );
		self::assertSame( array( 'processing' ), $order->transitions );
		self::assertSame( '01JE8Q0V7N1M2K3J4H5G6F7D8S', $order->transaction_id );
		self::assertSame(
			array(
				'type' => Flash::SUCCESS,
				'text' => 'Checked with the backend just now: the charge is over, and the order is up to date.',
				'keep' => array(),
			),
			Flash::take( 'order_1001' )
		);
	}

	public function test_a_charge_still_waiting_leaves_the_order_as_it_is(): void {
		$order = self::order();
		FakeWordPress::answer( 200, cobro_inmediato_test_charge() );

		OrderMetaBox::check();

		self::assertSame( array(), $order->transitions );
		self::assertSame( Flash::INFO, Flash::take( 'order_1001' )['type'] ?? null );
	}

	public function test_a_backend_that_cannot_be_reached_changes_nothing_and_says_so(): void {
		$order                    = self::order();
		FakeWordPress::$answers[] = new WP_Error( 'http_request_failed' );

		$back = OrderMetaBox::check();

		self::assertSame( $order->get_edit_order_url(), $back );
		self::assertSame( array(), $order->transitions );
		self::assertCount( 1, FakeWordPress::$requests );
		self::assertSame( Flash::ERROR, Flash::take( 'order_1001' )['type'] ?? null );
		self::assertSame( array( 'cobro-inmediato: Could not check the charge of order 1001: the backend answered 0 (unreachable).' ), FakeWordPress::$log );
	}

	public function test_a_store_that_is_not_connected_cannot_check(): void {
		$order = self::order();
		unset( FakeWordPress::$options[ Connection::OPTION ] );

		OrderMetaBox::check();

		self::assertSame( array(), FakeWordPress::$requests );
		self::assertSame( array(), $order->transitions );
		self::assertSame( Flash::ERROR, Flash::take( 'order_1001' )['type'] ?? null );
	}
}
