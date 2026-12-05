<?php
/**
 * A connection written in wp-config.php is not the settings page's to change.
 *
 * Each test runs in its own process: a constant, once defined, stays defined.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Admin\ConnectionActions;
use CobroInmediato\Admin\Flash;
use CobroInmediato\Connection;
use FakeWordPress;
use PHPUnit\Framework\Attributes\RunTestsInSeparateProcesses;
use PHPUnit\Framework\TestCase;

#[RunTestsInSeparateProcesses]
final class FixedConnectionTest extends TestCase {

	protected function setUp(): void {
		FakeWordPress::reset();
		$_POST = array();
	}

	private static function define_all(): void {
		define( 'COBRO_INMEDIATO_BACKEND_URL', 'https://api.example.com' );
		define( 'COBRO_INMEDIATO_STORE_ID', COBRO_INMEDIATO_TEST_STORE_ID );
		define( 'COBRO_INMEDIATO_STORE_SECRET', COBRO_INMEDIATO_TEST_STORE_SECRET );
		define( 'COBRO_INMEDIATO_NOTIFY_SECRET', COBRO_INMEDIATO_TEST_NOTIFY_SECRET );
	}

	public function test_a_connection_kept_in_the_database_is_not_fixed(): void {
		self::assertFalse( Connection::is_fixed() );
	}

	public function test_the_constants_connect_a_store_that_has_nothing_in_the_database(): void {
		self::define_all();

		self::assertTrue( Connection::is_fixed() );
		self::assertSame( COBRO_INMEDIATO_TEST_STORE_ID, Connection::current()?->store_id );
		self::assertSame( array(), FakeWordPress::$options );
	}

	public function test_one_constant_alone_is_enough_to_take_the_connection_out_of_the_page(): void {
		define( 'COBRO_INMEDIATO_BACKEND_URL', 'https://api.example.com' );

		self::assertTrue( Connection::is_fixed() );
		self::assertNull( Connection::current() );
	}

	public function test_the_connect_form_does_not_connect_a_fixed_store(): void {
		self::define_all();
		$_POST = array(
			'backend_url'        => 'https://other.example.com',
			'onboarding_code'    => COBRO_INMEDIATO_TEST_STORE_ID . '.' . str_repeat( 'k', 43 ),
			'pey_api_key'        => 'pey-test-key',
			'pey_webhook_secret' => 'whsec_UEVZLVdFQkhPT0stU0VDUkVULU5PVC1TVE9SRUQ=', // gitleaks:allow -- made up.
		);

		ConnectionActions::connect();

		self::assertSame( array(), FakeWordPress::$requests );
		self::assertSame( array(), FakeWordPress::$options );
		self::assertSame( Flash::ERROR, ConnectionActions::said()['type'] ?? null );
	}

	/**
	 * `wp cobro-inmediato connect` calls this directly. Connecting would retire the
	 * secrets in the file and lock the store out.
	 */
	public function test_a_fixed_store_is_not_connected_by_any_caller_and_nothing_is_sent(): void {
		self::define_all();
		$refused = false;

		try {
			Connection::establish(
				'https://api.example.com',
				COBRO_INMEDIATO_TEST_STORE_ID . '.' . str_repeat( 'k', 43 ),
				'pey-test-key',
				'whsec_UEVZLVdFQkhPT0stU0VDUkVULU5PVC1TVE9SRUQ=' // gitleaks:allow -- made up.
			);
		} catch ( \InvalidArgumentException $error ) {
			$refused = str_contains( $error->getMessage(), 'wp-config.php' );
		}

		self::assertTrue( $refused );
		self::assertSame( array(), FakeWordPress::$requests );
		self::assertSame( array(), FakeWordPress::$options );
	}

	public function test_the_disconnect_form_does_not_touch_a_fixed_store(): void {
		self::define_all();
		FakeWordPress::$options[ Connection::OPTION ] = array( 'store_id' => 'left alone' );

		ConnectionActions::disconnect();

		self::assertSame( array( 'store_id' => 'left alone' ), FakeWordPress::$options[ Connection::OPTION ] );
		self::assertNotNull( Connection::current() );
		self::assertSame( Flash::ERROR, ConnectionActions::said()['type'] ?? null );
	}

	public function test_the_pey_webhook_secret_of_a_fixed_store_can_still_be_replaced(): void {
		self::define_all();
		$_POST = array( 'pey_webhook_secret' => 'whsec_QS1ORVctV0VCSE9PSy1TRUNSRVQtTUFERS1VUA==' ); // gitleaks:allow -- made up.
		FakeWordPress::answer( 204, '' );

		ConnectionActions::pey_webhook_secret();

		self::assertCount( 1, FakeWordPress::$requests );
		self::assertSame( Flash::SUCCESS, ConnectionActions::said()['type'] ?? null );
	}
}
