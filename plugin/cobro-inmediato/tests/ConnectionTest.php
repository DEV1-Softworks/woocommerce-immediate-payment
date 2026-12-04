<?php
/**
 * Connecting a store, and what stays in WordPress afterwards.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Backend\BackendException;
use CobroInmediato\Connection;
use FakeWordPress;
use PHPUnit\Framework\TestCase;

final class ConnectionTest extends TestCase {

	private const PEY_API_KEY        = 'pey-test-key-THAT-MUST-NOT-BE-STORED';
	private const PEY_WEBHOOK_SECRET = 'whsec_UEVZLVdFQkhPT0stU0VDUkVULU5PVC1TVE9SRUQ='; // gitleaks:allow -- made up.

	protected function setUp(): void {
		FakeWordPress::reset();
	}

	private static function code(): string {
		return COBRO_INMEDIATO_TEST_STORE_ID . '.' . str_repeat( 'k', 43 );
	}

	/**
	 * @param array<string, mixed> $changes
	 */
	private static function backend_connects( array $changes = array() ): void {
		FakeWordPress::answer(
			201,
			$changes + array(
				'store_id'        => COBRO_INMEDIATO_TEST_STORE_ID,
				'store_secret'    => COBRO_INMEDIATO_TEST_STORE_SECRET,
				'notify_secret'   => COBRO_INMEDIATO_TEST_NOTIFY_SECRET,
				'pey_webhook_url' => 'https://api.example.com/v1/pey/webhooks/' . COBRO_INMEDIATO_TEST_STORE_ID,
			)
		);
	}

	private static function establish( string $backend_url = 'https://api.example.com' ): Connection {
		return Connection::establish( $backend_url, self::code(), self::PEY_API_KEY, self::PEY_WEBHOOK_SECRET );
	}

	public function test_a_store_that_never_connected_has_no_connection(): void {
		self::assertNull( Connection::current() );
	}

	public function test_connecting_sends_everything_in_one_request_and_keeps_the_stores_own_secrets(): void {
		self::backend_connects();

		$connection = self::establish();

		self::assertCount( 1, FakeWordPress::$requests );
		$sent = json_decode( FakeWordPress::$requests[0]['args']['body'], true );
		self::assertSame(
			array(
				'onboarding_code'    => self::code(),
				'pey_api_key'        => self::PEY_API_KEY,
				'pey_webhook_secret' => self::PEY_WEBHOOK_SECRET,
				'site_url'           => 'https://tienda.example',
			),
			$sent
		);
		self::assertSame( COBRO_INMEDIATO_TEST_STORE_ID, $connection->store_id );
		self::assertSame( COBRO_INMEDIATO_TEST_NOTIFY_SECRET, $connection->notify_secret() );
		self::assertSame(
			'https://api.example.com/v1/pey/webhooks/' . COBRO_INMEDIATO_TEST_STORE_ID,
			$connection->pey_webhook_url()
		);

		$current = Connection::current();
		self::assertNotNull( $current );
		self::assertSame( 'https://api.example.com', $current->backend_url );
	}

	public function test_the_pey_credentials_and_the_code_are_stored_nowhere(): void {
		self::backend_connects();

		self::establish();

		$stored = (string) json_encode( FakeWordPress::$options );
		self::assertStringNotContainsString( self::PEY_API_KEY, $stored );
		self::assertStringNotContainsString( self::PEY_WEBHOOK_SECRET, $stored );
		self::assertStringNotContainsString( str_repeat( 'k', 43 ), $stored );
	}

	public function test_the_connection_is_one_option_that_is_not_autoloaded(): void {
		self::backend_connects();

		self::establish();

		self::assertFalse( FakeWordPress::$options[ Connection::OPTION . ':autoload' ] );
		self::assertSame(
			array( 'backend_url', 'store_id', 'store_secret', 'notify_secret', 'connected_at' ),
			array_keys( FakeWordPress::$options[ Connection::OPTION ] )
		);
	}

	public function test_a_backend_on_plain_http_is_refused_before_anything_is_sent(): void {
		try {
			self::establish( 'http://api.example.com' );
			self::fail( 'A backend on plain http was accepted.' );
		} catch ( \InvalidArgumentException $error ) {
			self::assertSame( array(), FakeWordPress::$requests );
			self::assertStringNotContainsString( self::PEY_API_KEY, $error->getMessage() . $error->getTraceAsString() );
		}
	}

	public function test_a_backend_on_plain_http_is_accepted_on_a_local_site(): void {
		FakeWordPress::$environment = 'local';
		self::backend_connects();

		$connection = self::establish( 'http://backend:8787' );

		self::assertSame( 'http://backend:8787', $connection->backend_url );
	}

	public function test_a_code_that_is_not_a_code_is_refused_before_anything_is_sent(): void {
		$this->expectException( \InvalidArgumentException::class );

		try {
			Connection::establish( 'https://api.example.com', 'st_nonsense', self::PEY_API_KEY, self::PEY_WEBHOOK_SECRET );
		} finally {
			self::assertSame( array(), FakeWordPress::$requests );
		}
	}

	public function test_missing_pey_credentials_are_refused_before_anything_is_sent(): void {
		$this->expectException( \InvalidArgumentException::class );

		try {
			Connection::establish( 'https://api.example.com', self::code(), '  ', self::PEY_WEBHOOK_SECRET );
		} finally {
			self::assertSame( array(), FakeWordPress::$requests );
		}
	}

	public function test_an_answer_for_another_store_is_not_kept(): void {
		self::backend_connects( array( 'store_id' => 'st_ffffffffffffffffffffffff' ) );

		try {
			self::establish();
			self::fail( 'An answer for another store was accepted.' );
		} catch ( BackendException $error ) {
			self::assertSame( BackendException::INVALID_RESPONSE, $error->error_code );
			self::assertNull( Connection::current() );
		}
	}

	public function test_an_answer_without_usable_secrets_is_not_kept(): void {
		self::backend_connects( array( 'notify_secret' => '' ) );

		$this->expectException( BackendException::class );
		try {
			self::establish();
		} finally {
			self::assertNull( Connection::current() );
		}
	}

	public function test_a_refused_code_leaves_the_store_as_it_was(): void {
		FakeWordPress::answer(
			403,
			array(
				'error' => array(
					'code'    => 'invalid_onboarding_code',
					'message' => 'No.',
				),
			)
		);

		try {
			self::establish();
			self::fail( 'A refused code connected the store.' );
		} catch ( BackendException $error ) {
			self::assertSame( 'invalid_onboarding_code', $error->error_code );
			self::assertNull( Connection::current() );
		}
	}

	public function test_forgetting_removes_the_connection(): void {
		self::backend_connects();
		self::establish();

		Connection::forget();

		self::assertNull( Connection::current() );
		self::assertArrayNotHasKey( Connection::OPTION, FakeWordPress::$options );
	}

	public function test_a_stored_connection_that_is_damaged_counts_as_none(): void {
		FakeWordPress::$options[ Connection::OPTION ] = array(
			'backend_url'   => 'https://api.example.com',
			'store_id'      => 'not-a-store-id',
			'store_secret'  => COBRO_INMEDIATO_TEST_STORE_SECRET,
			'notify_secret' => COBRO_INMEDIATO_TEST_NOTIFY_SECRET,
		);
		self::assertNull( Connection::current() );

		FakeWordPress::$options[ Connection::OPTION ] = 'not even an array';
		self::assertNull( Connection::current() );
	}

	public function test_the_client_of_a_connection_signs_as_its_store(): void {
		self::backend_connects();
		$connection = self::establish();
		FakeWordPress::answer(
			200,
			array(
				'store_id' => COBRO_INMEDIATO_TEST_STORE_ID,
				'status'   => 'active',
			)
		);

		$connection->client()->get_store();

		$request = FakeWordPress::$requests[1];
		self::assertSame( 'https://api.example.com/v1/stores/' . COBRO_INMEDIATO_TEST_STORE_ID, $request['url'] );
		self::assertSame( COBRO_INMEDIATO_TEST_STORE_ID, $request['args']['headers']['cobro-store-id'] );
	}
}
