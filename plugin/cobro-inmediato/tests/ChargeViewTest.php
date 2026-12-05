<?php
/**
 * What the buyer's browser is told about a charge.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Backend\Charge;
use CobroInmediato\ChargeView;
use PHPUnit\Framework\Attributes\DataProvider;
use PHPUnit\Framework\TestCase;

final class ChargeViewTest extends TestCase {

	private const PAID_URL = 'https://tienda.example/checkout/order-received/1001/?key=wc_order_abcDEF123'; // gitleaks:allow -- a made-up order key.

	/** 2026-12-04T18:06:00+00:00, when the charge of the fixtures runs out. */
	private const EXPIRES_AT = 1796407560;

	/**
	 * @param array<string, mixed> $changes
	 * @return array<string, mixed>
	 */
	private static function view( array $changes = array(), int $now = self::EXPIRES_AT - 300 ): array {
		return ChargeView::of( Charge::from_array( cobro_inmediato_test_charge( $changes ) ), self::PAID_URL, $now );
	}

	public function test_the_fixture_expires_when_this_test_thinks_it_does(): void {
		self::assertSame( self::EXPIRES_AT, strtotime( cobro_inmediato_test_charge()['expires_at'] ) );
	}

	public function test_an_order_without_a_charge_says_so_and_nothing_else(): void {
		self::assertSame( array( 'status' => 'none' ), ChargeView::of( null, self::PAID_URL, self::EXPIRES_AT ) );
	}

	public function test_a_pending_qr_shows_the_code_and_the_seconds_left(): void {
		self::assertSame(
			array(
				'status'     => 'pending',
				'method'     => 'qr',
				'expires_in' => 300,
				'qr_string'  => '{"TYP":20,"v":{"DEV":"..."}}',
			),
			self::view()
		);
	}

	public function test_the_view_never_carries_what_only_the_store_should_know(): void {
		$view = self::view(
			array(
				'status'         => 'paid',
				'qr_string'      => null,
				'closed_at'      => '2026-12-04T18:03:12+00:00',
				'transaction_id' => '01JE8Q0V7N1M2K3J4H5G6F7D8S',
			)
		);

		self::assertSame( array( 'status', 'method', 'expires_in', 'redirect' ), array_keys( $view ) );
		$sent = (string) json_encode( $view );
		self::assertStringNotContainsString( COBRO_INMEDIATO_TEST_CHARGE_ID, $sent );
		self::assertStringNotContainsString( '01JE8Q0V7N1M2K3J4H5G6F7D8S', $sent );
		self::assertStringNotContainsString( hash( 'sha256', 'wc_order_abcDEF123' ), $sent );
	}

	public function test_time_left_is_never_negative(): void {
		self::assertSame( 0, self::view( now: self::EXPIRES_AT + 45 )['expires_in'] );
		self::assertSame( 0, self::view( array( 'expires_at' => 'not a date' ) )['expires_in'] );
	}

	public function test_the_countdown_is_of_what_is_on_screen_when_that_runs_out_first(): void {
		$view = self::view(
			array(
				'expires_at'    => '2026-12-04T18:08:00+00:00',
				'payable_until' => '2026-12-04T18:06:00+00:00',
			)
		);

		self::assertSame( 300, $view['expires_in'] );
	}

	public function test_a_request_on_a_phone_shows_its_last_four_digits_only(): void {
		$view = self::view(
			array(
				'method'      => 'push',
				'qr_string'   => null,
				'push_sent'   => true,
				'phone_last4' => '5678',
			)
		);

		self::assertTrue( $view['push_sent'] );
		self::assertSame( '5678', $view['phone_last4'] );
		self::assertArrayNotHasKey( 'qr_string', $view );
	}

	public function test_a_payment_link_is_shown_while_the_charge_is_pending(): void {
		$view = self::view(
			array(
				'method'           => 'link',
				'qr_string'        => null,
				'payment_link_url' => 'https://pay.pey.mx/l/abc',
			)
		);

		self::assertSame( 'https://pay.pey.mx/l/abc', $view['payment_link_url'] );
	}

	public function test_a_method_that_could_not_be_set_up_says_which_and_why(): void {
		$view = self::view(
			array(
				'status'    => 'failed',
				'method'    => null,
				'qr_string' => null,
				'failure'   => array(
					'method' => 'push',
					'code'   => 'pey_rejected',
				),
			)
		);

		self::assertSame( 'failed', $view['status'] );
		self::assertNull( $view['method'] );
		self::assertSame(
			array(
				'method' => 'push',
				'code'   => 'pey_rejected',
			),
			$view['failure']
		);
	}

	/**
	 * @return array<string, array{string}>
	 */
	public static function final_statuses(): array {
		return array(
			'paid'            => array( 'paid' ),
			'expired'         => array( 'expired' ),
			'amount mismatch' => array( 'amount_mismatch' ),
		);
	}

	#[DataProvider( 'final_statuses' )]
	public function test_a_charge_that_is_over_shows_nothing_to_pay_with( string $status ): void {
		$view = self::view(
			array(
				'status'           => $status,
				'payment_link_url' => 'https://pay.pey.mx/l/abc',
				'push_sent'        => true,
				'phone_last4'      => '5678',
				'failure'          => array(
					'method' => 'push',
					'code'   => 'pey_rejected',
				),
			)
		);

		foreach ( array( 'qr_string', 'payment_link_url', 'push_sent', 'phone_last4', 'failure' ) as $field ) {
			self::assertArrayNotHasKey( $field, $view );
		}
		self::assertSame( 'paid' === $status, isset( $view['redirect'] ) );
	}

	public function test_only_a_paid_charge_sends_the_buyer_to_the_order(): void {
		self::assertArrayNotHasKey( 'redirect', self::view() );
		self::assertSame( self::PAID_URL, self::view( array( 'status' => 'paid' ) )['redirect'] );
	}
}
