<?php
/**
 * The forms of the connection page: who may send them, and where what they carry ends up.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Admin\ConnectionActions;
use CobroInmediato\Admin\Flash;
use CobroInmediato\Backend\BackendException;
use CobroInmediato\Connection;
use FakeDeath;
use FakeWordPress;
use PHPUnit\Framework\Attributes\DataProvider;
use PHPUnit\Framework\TestCase;
use WP_Error;

final class ConnectionActionsTest extends TestCase {

	private const PEY_API_KEY        = 'pey-test-key-THAT-MUST-NOT-BE-STORED';
	private const PEY_WEBHOOK_SECRET = 'whsec_UEVZLVdFQkhPT0stU0VDUkVULU5PVC1TVE9SRUQ='; // gitleaks:allow -- made up.
	private const CODE_SECRET        = 'kkkkkkkkkkkkkkkkkkkkkkkkkkkkkkkkkkkkkkkkkkk';

	protected function setUp(): void {
		FakeWordPress::reset();
		$_POST = array();
	}

	protected function tearDown(): void {
		$_POST = array();
	}

	private static function code(): string {
		return COBRO_INMEDIATO_TEST_STORE_ID . '.' . self::CODE_SECRET;
	}

	/**
	 * What WordPress puts in $_POST: every value with its quotes and backslashes escaped.
	 *
	 * @param array<string, string> $changes
	 */
	private static function post_connect( array $changes = array() ): void {
		$_POST = array_map(
			'addslashes',
			$changes + array(
				'backend_url'        => 'https://api.example.com',
				'onboarding_code'    => self::code(),
				'pey_api_key'        => self::PEY_API_KEY,
				'pey_webhook_secret' => self::PEY_WEBHOOK_SECRET,
			)
		);
	}

	private static function backend_connects(): void {
		FakeWordPress::answer(
			201,
			array(
				'store_id'        => COBRO_INMEDIATO_TEST_STORE_ID,
				'store_secret'    => COBRO_INMEDIATO_TEST_STORE_SECRET,
				'notify_secret'   => COBRO_INMEDIATO_TEST_NOTIFY_SECRET,
				'pey_webhook_url' => 'https://api.example.com/v1/pey/webhooks/' . COBRO_INMEDIATO_TEST_STORE_ID,
			)
		);
	}

	private static function connected(): void {
		FakeWordPress::$options[ Connection::OPTION ] = array(
			'backend_url'   => 'https://api.example.com',
			'store_id'      => COBRO_INMEDIATO_TEST_STORE_ID,
			'store_secret'  => COBRO_INMEDIATO_TEST_STORE_SECRET,
			'notify_secret' => COBRO_INMEDIATO_TEST_NOTIFY_SECRET,
		);
	}

	/**
	 * Everything WordPress keeps after an action, as one text to search.
	 */
	private static function kept(): string {
		return (string) json_encode( array( FakeWordPress::$options, FakeWordPress::$transients, FakeWordPress::$log ) );
	}

	private static function assert_no_pey_credential_is_kept(): void {
		$kept = self::kept();
		self::assertStringNotContainsString( self::PEY_API_KEY, $kept );
		self::assertStringNotContainsString( self::PEY_WEBHOOK_SECRET, $kept );
		self::assertStringNotContainsString( substr( self::PEY_WEBHOOK_SECRET, 6 ), $kept );
		self::assertStringNotContainsString( self::CODE_SECRET, $kept );
	}

	/**
	 * @return array<string, array{callable(): void, string}>
	 */
	public static function actions(): array {
		return array(
			'connect'            => array( array( ConnectionActions::class, 'connect' ), ConnectionActions::CONNECT ),
			'pey webhook secret' => array( array( ConnectionActions::class, 'pey_webhook_secret' ), ConnectionActions::PEY_WEBHOOK_SECRET ),
			'disconnect'         => array( array( ConnectionActions::class, 'disconnect' ), ConnectionActions::DISCONNECT ),
		);
	}

	/**
	 * @param callable(): void $action
	 */
	#[DataProvider( 'actions' )]
	public function test_an_action_checks_the_capability_and_then_its_own_nonce( callable $action, string $nonce ): void {
		self::connected();
		self::post_connect();
		FakeWordPress::$answers[] = new WP_Error( 'http_request_failed' );

		$action();

		self::assertSame( array( 'can:manage_woocommerce', 'nonce:' . $nonce ), array_slice( FakeWordPress::$checked, 0, 2 ) );
	}

	/**
	 * @param callable(): void $action
	 */
	#[DataProvider( 'actions' )]
	public function test_a_user_who_may_not_manage_the_store_changes_nothing( callable $action ): void {
		self::connected();
		self::post_connect();
		FakeWordPress::$can = false;
		$before             = FakeWordPress::$options;

		try {
			$action();
			self::fail( 'The action went on.' );
		} catch ( FakeDeath $death ) {
			self::assertSame( 403, $death->getCode() );
		}

		self::assertSame( array(), FakeWordPress::$requests );
		self::assertSame( $before, FakeWordPress::$options );
		self::assertSame( array(), FakeWordPress::$transients );
	}

	/**
	 * @param callable(): void $action
	 */
	#[DataProvider( 'actions' )]
	public function test_a_request_without_a_valid_nonce_changes_nothing( callable $action ): void {
		self::connected();
		self::post_connect();
		FakeWordPress::$nonce_valid = false;
		$before                     = FakeWordPress::$options;

		try {
			$action();
			self::fail( 'The action went on.' );
		} catch ( FakeDeath $death ) {
			self::assertSame( 403, $death->getCode() );
		}

		self::assertSame( array(), FakeWordPress::$requests );
		self::assertSame( $before, FakeWordPress::$options );
		self::assertSame( array(), FakeWordPress::$transients );
	}

	public function test_connecting_sends_what_was_entered_in_one_request(): void {
		self::post_connect();
		self::backend_connects();

		ConnectionActions::connect();

		self::assertCount( 1, FakeWordPress::$requests );
		self::assertSame( 'https://api.example.com/v1/stores/connect', FakeWordPress::$requests[0]['url'] );
		self::assertSame(
			array(
				'onboarding_code'    => self::code(),
				'pey_api_key'        => self::PEY_API_KEY,
				'pey_webhook_secret' => self::PEY_WEBHOOK_SECRET,
				'site_url'           => 'https://tienda.example',
			),
			json_decode( FakeWordPress::$requests[0]['args']['body'], true )
		);
		self::assertNotNull( Connection::current() );
		self::assertSame( Flash::SUCCESS, ConnectionActions::said()['type'] ?? null );
	}

	public function test_connecting_keeps_no_pey_credential_and_no_code_anywhere(): void {
		self::post_connect();
		self::backend_connects();

		ConnectionActions::connect();

		self::assert_no_pey_credential_is_kept();
	}

	public function test_a_credential_reaches_the_backend_exactly_as_it_was_typed(): void {
		$odd = 'k%2Fey<b>\'"\\+/=';
		self::post_connect( array( 'pey_api_key' => "  $odd " ) );
		self::backend_connects();

		ConnectionActions::connect();

		self::assertSame( $odd, json_decode( FakeWordPress::$requests[0]['args']['body'], true )['pey_api_key'] );
	}

	public function test_the_address_of_the_store_can_be_another_one(): void {
		self::post_connect( array( 'site_url' => 'https://tienda.internal.example/' ) );
		self::backend_connects();

		ConnectionActions::connect();

		self::assertSame( 'https://tienda.internal.example', json_decode( FakeWordPress::$requests[0]['args']['body'], true )['site_url'] );
	}

	/**
	 * @return array<string, array{array<string, string>}>
	 */
	public static function unusable_forms(): array {
		return array(
			'no backend URL'             => array( array( 'backend_url' => '' ) ),
			'a backend URL with a path'  => array( array( 'backend_url' => 'https://api.example.com/v1' ) ),
			'a backend on plain http'    => array( array( 'backend_url' => 'http://api.example.com' ) ),
			'half an onboarding code'    => array( array( 'onboarding_code' => COBRO_INMEDIATO_TEST_STORE_ID ) ),
			'no Pey API key'             => array( array( 'pey_api_key' => '' ) ),
			'no Pey webhook secret'      => array( array( 'pey_webhook_secret' => '' ) ),
			'a key with a space inside'  => array( array( 'pey_api_key' => 'pey key' ) ),
			'a secret with a line break' => array( array( 'pey_webhook_secret' => "whsec_abc\ndef" ) ),
			'a code with a space inside' => array( array( 'onboarding_code' => COBRO_INMEDIATO_TEST_STORE_ID . '. ' . self::CODE_SECRET ) ),
		);
	}

	/**
	 * @param array<string, string> $changes
	 */
	#[DataProvider( 'unusable_forms' )]
	public function test_a_form_that_cannot_work_sends_nothing_and_says_why( array $changes ): void {
		self::post_connect( $changes );

		ConnectionActions::connect();

		self::assertSame( array(), FakeWordPress::$requests );
		self::assertNull( Connection::current() );
		$said = ConnectionActions::said();
		self::assertSame( Flash::ERROR, $said['type'] ?? null );
		self::assertNotSame( '', $said['text'] ?? '' );
	}

	public function test_a_form_that_went_wrong_gets_its_addresses_back_and_nothing_else(): void {
		self::post_connect( array( 'site_url' => 'https://tienda.internal.example' ) );
		FakeWordPress::answer( 403, array( 'error' => array( 'code' => 'invalid_onboarding_code' ) ) );

		ConnectionActions::connect();

		self::assert_no_pey_credential_is_kept();
		self::assertSame(
			array(
				'backend_url' => 'https://api.example.com',
				'site_url'    => 'https://tienda.internal.example',
			),
			ConnectionActions::said()['keep'] ?? null
		);
	}

	public function test_a_refusal_is_logged_by_its_code_and_nothing_that_was_entered(): void {
		self::post_connect();
		FakeWordPress::answer( 422, array( 'error' => array( 'code' => 'pey_key_rejected' ) ) );

		ConnectionActions::connect();

		self::assertSame( array( 'cobro-inmediato: Could not connect: the backend answered 422 (pey_key_rejected).' ), FakeWordPress::$log );
		self::assertNull( Connection::current() );
	}

	public function test_a_connect_request_is_sent_once_even_when_it_fails(): void {
		self::post_connect();
		FakeWordPress::$answers[] = new WP_Error( 'http_request_failed' );

		ConnectionActions::connect();

		self::assertCount( 1, FakeWordPress::$requests );
		self::assertSame( Flash::ERROR, ConnectionActions::said()['type'] ?? null );
	}

	/**
	 * @return array<string, array{BackendException, string}>
	 */
	public static function connect_refusals(): array {
		return array(
			'a code that is no good'  => array( new BackendException( 'invalid_onboarding_code', 403 ), 'onboarding code' ),
			'a key Pey rejects'       => array( new BackendException( 'pey_key_rejected', 422 ), 'still good' ),
			'Pey is down'             => array( new BackendException( 'pey_unavailable', 503 ), 'Pey did not answer' ),
			'a value of a wrong kind' => array( new BackendException( 'invalid_request', 400 ), 'whsec_' ),
			'no answer'               => array( BackendException::unreachable(), 'could not be reached' ),
			'a server error'          => array( new BackendException( 'http_error', 500 ), 'could not be reached' ),
			'anything else'           => array( new BackendException( 'http_error', 404 ), '(http_error, HTTP 404)' ),
		);
	}

	#[DataProvider( 'connect_refusals' )]
	public function test_each_refusal_of_a_connect_has_its_own_explanation( BackendException $error, string $expected ): void {
		self::assertStringContainsString( $expected, ConnectionActions::connect_refusal( $error ) );
	}

	public function test_replacing_the_webhook_secret_sends_it_alone_in_a_signed_request(): void {
		self::connected();
		$_POST = array( 'pey_webhook_secret' => self::PEY_WEBHOOK_SECRET );
		FakeWordPress::answer( 204, '' );

		ConnectionActions::pey_webhook_secret();

		self::assertCount( 1, FakeWordPress::$requests );
		$request = FakeWordPress::$requests[0];
		self::assertSame( 'https://api.example.com/v1/stores/' . COBRO_INMEDIATO_TEST_STORE_ID . '/pey-webhook-secret', $request['url'] );
		self::assertSame( 'PUT', $request['args']['method'] );
		self::assertSame( array( 'pey_webhook_secret' => self::PEY_WEBHOOK_SECRET ), json_decode( $request['args']['body'], true ) );
		self::assertArrayHasKey( 'webhook-signature', $request['args']['headers'] );
		self::assertSame( Flash::SUCCESS, ConnectionActions::said()['type'] ?? null );
	}

	/**
	 * The secrets this site keeps must not be enough to change the account that is paid.
	 */
	public function test_a_pey_api_key_posted_to_the_form_is_never_sent(): void {
		self::connected();
		$_POST = array(
			'pey_api_key'        => self::PEY_API_KEY,
			'pey_webhook_secret' => self::PEY_WEBHOOK_SECRET,
		);
		FakeWordPress::answer( 204, '' );

		ConnectionActions::pey_webhook_secret();

		self::assertCount( 1, FakeWordPress::$requests );
		self::assertStringNotContainsString( self::PEY_API_KEY, (string) wp_json_encode( FakeWordPress::$requests ) );
		self::assert_no_pey_credential_is_kept();
	}

	public function test_a_pey_api_key_alone_sends_nothing(): void {
		self::connected();
		$_POST = array( 'pey_api_key' => self::PEY_API_KEY );

		ConnectionActions::pey_webhook_secret();

		self::assertSame( array(), FakeWordPress::$requests );
		self::assertSame( Flash::ERROR, ConnectionActions::said()['type'] ?? null );
		self::assert_no_pey_credential_is_kept();
	}

	public function test_replacing_the_webhook_secret_keeps_it_nowhere(): void {
		self::connected();
		$_POST = array( 'pey_webhook_secret' => self::PEY_WEBHOOK_SECRET );
		FakeWordPress::answer( 400, array( 'error' => array( 'code' => 'invalid_request' ) ) );

		ConnectionActions::pey_webhook_secret();

		self::assert_no_pey_credential_is_kept();
		self::assertSame( Flash::ERROR, ConnectionActions::said()['type'] ?? null );
	}

	public function test_replacing_with_nothing_entered_sends_nothing(): void {
		self::connected();
		$_POST = array( 'pey_webhook_secret' => ' ' );

		ConnectionActions::pey_webhook_secret();

		self::assertSame( array(), FakeWordPress::$requests );
		self::assertSame( Flash::ERROR, ConnectionActions::said()['type'] ?? null );
	}

	public function test_a_value_that_cannot_be_a_secret_sends_nothing(): void {
		self::connected();
		$_POST = array( 'pey_webhook_secret' => "whsec_two\nlines" );

		ConnectionActions::pey_webhook_secret();

		self::assertSame( array(), FakeWordPress::$requests );
		self::assertSame( Flash::ERROR, ConnectionActions::said()['type'] ?? null );
	}

	public function test_a_store_that_is_not_connected_has_no_secret_to_replace(): void {
		$_POST = array( 'pey_webhook_secret' => self::PEY_WEBHOOK_SECRET );

		ConnectionActions::pey_webhook_secret();

		self::assertSame( array(), FakeWordPress::$requests );
		self::assertSame( Flash::ERROR, ConnectionActions::said()['type'] ?? null );
	}

	/**
	 * @return array<string, array{BackendException, string}>
	 */
	public static function replace_refusals(): array {
		return array(
			'a secret of a wrong kind'      => array( new BackendException( 'invalid_request', 400 ), 'whsec_' ),
			'a signature no longer taken'   => array( BackendException::not_authorized(), 'Connect it again' ),
			'a store that is not active'    => array( new BackendException( 'forbidden', 403 ), 'Connect it again' ),
			'no answer: an unknown outcome' => array( BackendException::unreachable(), 'not known' ),
			'anything else'                 => array( new BackendException( 'http_error', 404 ), '(http_error, HTTP 404)' ),
		);
	}

	#[DataProvider( 'replace_refusals' )]
	public function test_each_refusal_of_a_new_webhook_secret_has_its_own_explanation( BackendException $error, string $expected ): void {
		self::assertStringContainsString( $expected, ConnectionActions::replace_refusal( $error ) );
	}

	public function test_disconnecting_forgets_the_connection_and_asks_the_backend_nothing(): void {
		self::connected();

		ConnectionActions::disconnect();

		self::assertNull( Connection::current() );
		self::assertArrayNotHasKey( Connection::OPTION, FakeWordPress::$options );
		self::assertSame( array(), FakeWordPress::$requests );
		self::assertSame( Flash::INFO, ConnectionActions::said()['type'] ?? null );
	}
}
