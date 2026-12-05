<?php
/**
 * A charge is only built from an answer that really is one.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Backend\BackendException;
use CobroInmediato\Backend\Charge;
use PHPUnit\Framework\Attributes\DataProvider;
use PHPUnit\Framework\TestCase;

final class ChargeTest extends TestCase {

	public function test_a_pending_charge_shows_what_to_pay_with(): void {
		$charge = Charge::from_array( cobro_inmediato_test_charge() );

		self::assertSame( COBRO_INMEDIATO_TEST_CHARGE_ID, $charge->charge_id );
		self::assertSame( '150.00', $charge->amount );
		self::assertSame( Charge::METHOD_QR, $charge->method );
		self::assertNotNull( $charge->qr_string );
		self::assertTrue( $charge->is_open() );
		self::assertFalse( $charge->push_sent );
		self::assertNull( $charge->transaction_id );
	}

	public function test_a_failed_charge_says_which_method_failed_and_why(): void {
		$charge = Charge::from_array(
			cobro_inmediato_test_charge(
				array(
					'status'    => 'failed',
					'method'    => null,
					'qr_string' => null,
					'failure'   => array(
						'method' => 'push',
						'code'   => 'pey_rejected',
					),
				)
			)
		);

		self::assertTrue( $charge->is_open() );
		self::assertNull( $charge->method );
		self::assertSame( 'push', $charge->failure_method );
		self::assertSame( 'pey_rejected', $charge->failure_code );
	}

	public function test_a_push_request_shows_the_last_digits_of_the_phone(): void {
		$charge = Charge::from_array(
			cobro_inmediato_test_charge(
				array(
					'method'      => 'push',
					'qr_string'   => null,
					'push_sent'   => true,
					'phone_last4' => '4321',
				)
			)
		);

		self::assertTrue( $charge->push_sent );
		self::assertSame( '4321', $charge->phone_last4 );
	}

	public function test_a_paid_charge_is_final_and_names_its_transaction(): void {
		$charge = Charge::from_array(
			cobro_inmediato_test_charge(
				array(
					'status'         => 'paid',
					'qr_string'      => null,
					'closed_at'      => '2026-12-04T18:03:12+00:00',
					'transaction_id' => '01JE8Q0V7N1M2K3J4H5G6F7D8S',
				)
			)
		);

		self::assertFalse( $charge->is_open() );
		self::assertSame( '01JE8Q0V7N1M2K3J4H5G6F7D8S', $charge->transaction_id );
		self::assertSame( '2026-12-04T18:03:12+00:00', $charge->closed_at );
	}

	/**
	 * @return array<string, array{array<string, mixed>}>
	 */
	public static function answers_that_are_not_a_charge(): array {
		return array(
			'no charge id'                 => array( array( 'charge_id' => null ) ),
			'a charge id of another shape' => array( array( 'charge_id' => 'ch_../../stores' ) ),
			'an unknown status'            => array( array( 'status' => 'refunded' ) ),
			'an amount as a number'        => array( array( 'amount' => 150.0 ) ),
			'an amount with one decimal'   => array( array( 'amount' => '150.0' ) ),
			'an unknown method'            => array( array( 'method' => 'card' ) ),
			'a link that is not https'     => array( array( 'payment_link_url' => 'javascript:alert(1)' ) ),
			'a QR that is not text'        => array( array( 'qr_string' => array( 'x' ) ) ),
			'no expiry'                    => array( array( 'expires_at' => null ) ),
			'no order'                     => array( array( 'order_id' => null ) ),
			'a failure that is text'       => array( array( 'failure' => 'pey_rejected' ) ),
		);
	}

	/**
	 * @param array<string, mixed> $changes
	 */
	#[DataProvider( 'answers_that_are_not_a_charge' )]
	public function test_an_answer_that_is_not_a_charge_is_refused( array $changes ): void {
		$this->expectException( BackendException::class );

		try {
			Charge::from_array( cobro_inmediato_test_charge( $changes ) );
		} catch ( BackendException $error ) {
			self::assertSame( BackendException::INVALID_RESPONSE, $error->error_code );
			throw $error;
		}
	}
}
