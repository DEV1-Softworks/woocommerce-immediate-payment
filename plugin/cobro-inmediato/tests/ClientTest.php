<?php
/**
 * What the plugin sends to the backend, and what it makes of the answers.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Backend\BackendException;
use CobroInmediato\Backend\Client;
use CobroInmediato\Backend\RequestSigner;
use FakeWordPress;
use PHPUnit\Framework\TestCase;

final class ClientTest extends TestCase {

	protected function setUp(): void {
		FakeWordPress::reset();
	}

	private static function client(): Client {
		return new Client(
			'https://api.example.com',
			COBRO_INMEDIATO_TEST_STORE_ID,
			new RequestSigner( COBRO_INMEDIATO_TEST_STORE_ID, COBRO_INMEDIATO_TEST_STORE_SECRET )
		);
	}

	private static function failure( callable $call ): BackendException {
		try {
			$call();
		} catch ( BackendException $error ) {
			return $error;
		}
		self::fail( 'The request did not fail.' );
	}

	public function test_a_charge_request_is_signed_over_the_body_that_is_sent(): void {
		FakeWordPress::answer( 201, cobro_inmediato_test_charge() );
		$fields = array(
			'order_id' => '1001',
			'amount'   => '150.00',
		);

		$charge = self::client()->create_charge( $fields );

		self::assertSame( COBRO_INMEDIATO_TEST_CHARGE_ID, $charge->charge_id );
		$request = FakeWordPress::$requests[0];
		$headers = $request['args']['headers'];
		self::assertSame( 'https://api.example.com/v1/charges', $request['url'] );
		self::assertSame( 'POST', $request['args']['method'] );
		self::assertSame( '{"order_id":"1001","amount":"150.00"}', $request['args']['body'] );
		self::assertSame( hash( 'sha256', $request['args']['body'] ), $headers['cobro-content-sha256'] );
		self::assertSame( 'application/json', $headers['Content-Type'] );
		self::assertSame( 0, $request['args']['redirection'] );

		// The backend would verify it exactly like this.
		$expected = ( new RequestSigner( COBRO_INMEDIATO_TEST_STORE_ID, COBRO_INMEDIATO_TEST_STORE_SECRET ) )->headers(
			'POST',
			'/v1/charges',
			$request['args']['body'],
			$headers['webhook-id'],
			(int) $headers['webhook-timestamp']
		);
		self::assertSame( $expected['webhook-signature'], $headers['webhook-signature'] );
	}

	public function test_reading_a_charge_sends_no_body(): void {
		FakeWordPress::answer( 200, cobro_inmediato_test_charge() );

		self::client()->get_charge( COBRO_INMEDIATO_TEST_CHARGE_ID );

		$request = FakeWordPress::$requests[0];
		self::assertSame( 'GET', $request['args']['method'] );
		self::assertSame( 'https://api.example.com/v1/charges/' . COBRO_INMEDIATO_TEST_CHARGE_ID, $request['url'] );
		self::assertArrayNotHasKey( 'body', $request['args'] );
		self::assertSame( hash( 'sha256', '' ), $request['args']['headers']['cobro-content-sha256'] );
	}

	public function test_switching_method_goes_to_the_charge(): void {
		FakeWordPress::answer( 200, cobro_inmediato_test_charge() );

		self::client()->switch_method(
			COBRO_INMEDIATO_TEST_CHARGE_ID,
			array(
				'method' => 'push',
				'phone'  => '5512345678',
			)
		);

		self::assertSame(
			'https://api.example.com/v1/charges/' . COBRO_INMEDIATO_TEST_CHARGE_ID . '/switch-method',
			FakeWordPress::$requests[0]['url']
		);
	}

	public function test_the_backends_error_code_reaches_the_caller_with_how_long_to_wait(): void {
		FakeWordPress::answer(
			409,
			array(
				'error' => array(
					'code'    => 'charge_in_progress',
					'message' => 'Another request is setting up this charge.',
				),
			),
			array( 'retry-after' => '3' )
		);

		$error = self::failure( static fn () => self::client()->create_charge( array( 'order_id' => '1001' ) ) );

		self::assertSame( 'charge_in_progress', $error->error_code );
		self::assertSame( 409, $error->status );
		self::assertSame( 3, $error->retry_after );
		self::assertFalse( $error->is_temporary() );
	}

	public function test_a_refusal_by_the_gateway_in_front_of_the_backend_is_not_authorized(): void {
		FakeWordPress::answer( 403, array( 'message' => 'Forbidden' ) );

		$error = self::failure( static fn () => self::client()->get_store() );

		self::assertSame( BackendException::NOT_AUTHORIZED, $error->error_code );
	}

	public function test_a_backend_that_does_not_answer_is_unreachable_and_worth_another_try(): void {
		FakeWordPress::$answers[] = new \WP_Error();

		$error = self::failure( static fn () => self::client()->get_store() );

		self::assertSame( BackendException::UNREACHABLE, $error->error_code );
		self::assertTrue( $error->is_temporary() );
	}

	public function test_a_server_error_without_a_code_is_temporary(): void {
		FakeWordPress::answer( 502, '<html>Bad Gateway</html>' );

		$error = self::failure( static fn () => self::client()->get_store() );

		self::assertSame( 'http_error', $error->error_code );
		self::assertTrue( $error->is_temporary() );
	}

	public function test_a_success_that_is_not_json_is_not_believed(): void {
		FakeWordPress::answer( 200, 'OK' );

		$error = self::failure( static fn () => self::client()->get_store() );

		self::assertSame( BackendException::INVALID_RESPONSE, $error->error_code );
	}

	public function test_an_error_never_quotes_the_request_or_the_answer(): void {
		FakeWordPress::answer(
			400,
			array(
				'error' => array(
					'code'    => 'invalid_request',
					'message' => 'echo 5512345678',
				),
			)
		);

		$error = self::failure(
			static fn () => self::client()->switch_method(
				COBRO_INMEDIATO_TEST_CHARGE_ID,
				array(
					'method' => 'push',
					'phone'  => '5512345678',
				)
			)
		);

		self::assertStringNotContainsString( '5512345678', $error->getMessage() . $error->getTraceAsString() );
	}

	public function test_connecting_is_the_one_request_that_is_not_signed(): void {
		FakeWordPress::answer( 201, array( 'store_id' => COBRO_INMEDIATO_TEST_STORE_ID ) );

		Client::connect( 'https://api.example.com', array( 'onboarding_code' => 'code' ) );

		$request = FakeWordPress::$requests[0];
		self::assertSame( 'https://api.example.com/v1/stores/connect', $request['url'] );
		self::assertArrayNotHasKey( 'webhook-signature', $request['args']['headers'] );
	}
}
