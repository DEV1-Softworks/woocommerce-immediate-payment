<?php
/**
 * The routes the payment page asks: who may ask, and what they are told.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Connection;
use CobroInmediato\OrderCharges;
use CobroInmediato\Rest\ChargeRoutes;
use CobroInmediato\Settings;
use FakeWordPress;
use PHPUnit\Framework\Attributes\DataProvider;
use PHPUnit\Framework\TestCase;
use WC_Order;
use WP_Error;
use WP_REST_Request;
use WP_REST_Response;

final class ChargeRoutesTest extends TestCase {

	private const ORDER_KEY = 'wc_order_abcDEF123'; // gitleaks:allow -- a made-up order key.
	private const PHONE     = '5587654321';

	private WC_Order $order;

	protected function setUp(): void {
		FakeWordPress::reset();
		FakeWordPress::$options[ Connection::OPTION ]      = array(
			'backend_url'   => 'https://api.example.com',
			'store_id'      => COBRO_INMEDIATO_TEST_STORE_ID,
			'store_secret'  => COBRO_INMEDIATO_TEST_STORE_SECRET,
			'notify_secret' => COBRO_INMEDIATO_TEST_NOTIFY_SECRET,
		);
		$this->order                                       = new WC_Order();
		$this->order->meta[ OrderCharges::META_CHARGE_ID ] = COBRO_INMEDIATO_TEST_CHARGE_ID;
		FakeWordPress::$orders[1001]                       = $this->order;
	}

	/**
	 * @param array<string, mixed> $params
	 */
	private static function request( array $params = array() ): WP_REST_Request {
		return new WP_REST_Request(
			$params + array(
				'order_id' => 1001,
				'key'      => self::ORDER_KEY,
			),
			'/cobro-inmediato/v1/orders/1001/charge'
		);
	}

	/**
	 * @return array<string, mixed>
	 */
	private static function shown( WP_REST_Response|WP_Error $answer ): array {
		self::assertInstanceOf( WP_REST_Response::class, $answer );
		return $answer->get_data();
	}

	private static function assert_refused( string $code, int $status, WP_REST_Response|WP_Error|bool $answer ): WP_Error {
		self::assertInstanceOf( WP_Error::class, $answer );
		self::assertSame( 'cobro_inmediato_' . $code, $answer->get_error_code() );
		self::assertSame( $status, $answer->get_error_data()['status'] );
		return $answer;
	}

	/**
	 * @return array<string, mixed>
	 */
	private static function sent( int $index = 0 ): array {
		return json_decode( FakeWordPress::$requests[ $index ]['args']['body'], true );
	}

	private static function offer_payment_links(): void {
		FakeWordPress::$options[ Settings::OPTION ] = array( 'payment_link' => 'yes' );
	}

	/**
	 * @return array<string, mixed>
	 */
	private static function push_charge(): array {
		return cobro_inmediato_test_charge(
			array(
				'method'      => 'push',
				'qr_string'   => null,
				'push_sent'   => true,
				'phone_last4' => '4321',
			)
		);
	}

	// --- Who may ask ---------------------------------------------------------

	public function test_both_routes_are_registered_behind_the_order_key(): void {
		ChargeRoutes::register();

		$show   = FakeWordPress::$routes['cobro-inmediato/v1/orders/(?P<order_id>\d+)/charge'];
		$choose = FakeWordPress::$routes['cobro-inmediato/v1/orders/(?P<order_id>\d+)/method'];
		self::assertSame( 'GET', $show['methods'] );
		self::assertSame( 'POST', $choose['methods'] );
		foreach ( array( $show, $choose ) as $route ) {
			self::assertSame( array( ChargeRoutes::class, 'has_order_key' ), $route['permission_callback'] );
			self::assertTrue( $route['args']['key']['required'] );
		}
	}

	public function test_the_order_key_opens_the_routes(): void {
		self::assertTrue( ChargeRoutes::has_order_key( self::request() ) );
	}

	/**
	 * @return array<string, array{array<string, mixed>}>
	 */
	public static function requests_without_the_right_key(): array {
		return array(
			'a wrong key'             => array( array( 'key' => 'wc_order_SOMETHINGELSE' ) ),
			'a key that only starts'  => array( array( 'key' => 'wc_order_abc' ) ),
			'no key'                  => array( array( 'key' => '' ) ),
			'a key that is not text'  => array( array( 'key' => array( self::ORDER_KEY ) ) ),
			'an order that is not'    => array( array( 'order_id' => 4040 ) ),
			'an order of another way' => array( array( 'order_id' => 2002 ) ),
		);
	}

	/**
	 * @param array<string, mixed> $params
	 */
	#[DataProvider( 'requests_without_the_right_key' )]
	public function test_anything_else_gets_the_same_refusal_and_asks_the_backend_nothing( array $params ): void {
		FakeWordPress::$orders[2002] = new WC_Order( id: 2002, payment_method: 'bacs' );
		$request                     = self::request( $params );

		$refusal = self::assert_refused( 'not_found', 404, ChargeRoutes::has_order_key( $request ) );
		self::assert_refused( 'not_found', 404, ChargeRoutes::show( $request ) );
		self::assert_refused( 'not_found', 404, ChargeRoutes::choose( $request ) );

		self::assertSame( array( 'status' => 404 ), $refusal->get_error_data() );
		self::assertSame( array(), FakeWordPress::$requests );
	}

	// --- Looking at the charge -----------------------------------------------

	public function test_the_charge_is_read_from_the_backend_and_shown_without_its_ids(): void {
		FakeWordPress::answer( 200, cobro_inmediato_test_charge( array( 'expires_at' => gmdate( 'c', time() + 200 ) ) ) );

		$view = self::shown( ChargeRoutes::show( self::request() ) );

		self::assertStringEndsWith( '/v1/charges/' . COBRO_INMEDIATO_TEST_CHARGE_ID, FakeWordPress::$requests[0]['url'] );
		self::assertSame( 'pending', $view['status'] );
		self::assertSame( '{"TYP":20,"v":{"DEV":"..."}}', $view['qr_string'] );
		self::assertGreaterThan( 190, $view['expires_in'] );
		self::assertLessThanOrEqual( 200, $view['expires_in'] );
		$body = (string) json_encode( $view );
		self::assertStringNotContainsString( COBRO_INMEDIATO_TEST_CHARGE_ID, $body );
		self::assertStringNotContainsString( 'whsec_', $body );
	}

	public function test_an_order_without_a_charge_is_shown_as_such(): void {
		unset( $this->order->meta[ OrderCharges::META_CHARGE_ID ] );

		self::assertSame( array( 'status' => 'none' ), self::shown( ChargeRoutes::show( self::request() ) ) );
		self::assertSame( array(), FakeWordPress::$requests );
	}

	public function test_seeing_that_the_charge_was_paid_completes_the_order_and_says_where_to_go(): void {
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

		$view = self::shown( ChargeRoutes::show( self::request() ) );

		self::assertSame( 'paid', $view['status'] );
		self::assertSame( $this->order->get_checkout_order_received_url(), $view['redirect'] );
		self::assertSame( array( 'processing' ), $this->order->transitions );
	}

	public function test_a_store_that_is_not_connected_has_nothing_to_show(): void {
		FakeWordPress::$options = array();

		self::assert_refused( 'unavailable', 503, ChargeRoutes::show( self::request() ) );
		self::assert_refused( 'unavailable', 503, ChargeRoutes::choose( self::request( array( 'method' => 'qr' ) ) ) );
		self::assertSame( array(), FakeWordPress::$requests );
	}

	public function test_a_backend_that_cannot_be_reached_asks_the_page_to_try_again(): void {
		FakeWordPress::$answers[] = new WP_Error();

		self::assert_refused( 'try_again', 503, ChargeRoutes::show( self::request() ) );

		self::assertCount( 1, FakeWordPress::$log );
		self::assertStringStartsWith( 'cobro-inmediato: Payment page of order 1001', FakeWordPress::$log[0] );
		self::assertStringNotContainsString( self::ORDER_KEY, FakeWordPress::$log[0] );
	}

	public function test_a_backend_that_refuses_the_store_is_logged_and_the_buyer_only_told_to_wait(): void {
		FakeWordPress::answer( 409, array( 'error' => array( 'code' => 'store_must_reconnect' ) ) );

		$refusal = self::assert_refused( 'unavailable', 503, ChargeRoutes::show( self::request() ) );

		self::assertStringNotContainsString( 'reconnect', (string) json_encode( array( $refusal->get_error_message(), $refusal->get_error_data() ) ) );
		self::assertStringContainsString( '409 (store_must_reconnect)', FakeWordPress::$log[0] );
	}

	// --- Choosing how to pay -------------------------------------------------

	public function test_a_request_to_a_phone_sends_ten_digits_and_shows_four(): void {
		FakeWordPress::answer( 200, self::push_charge() );
		$request = self::request(
			array(
				'method' => 'push',
				'phone'  => '+52 (55) 8765-4321',
			)
		);

		$view = self::shown( ChargeRoutes::choose( $request ) );

		self::assertStringEndsWith( '/v1/charges/' . COBRO_INMEDIATO_TEST_CHARGE_ID . '/switch-method', FakeWordPress::$requests[0]['url'] );
		self::assertSame(
			array(
				'method' => 'push',
				'phone'  => self::PHONE,
			),
			self::sent()
		);
		self::assertTrue( $view['push_sent'] );
		self::assertSame( '4321', $view['phone_last4'] );
		self::assertStringNotContainsString( self::PHONE, (string) json_encode( $view ) );
	}

	public function test_the_phone_is_kept_nowhere_in_the_store(): void {
		FakeWordPress::answer( 200, self::push_charge() );

		ChargeRoutes::choose(
			self::request(
				array(
					'method' => 'push',
					'phone'  => self::PHONE,
				)
			)
		);

		$kept = (string) json_encode( array( $this->order->meta, $this->order->notes, FakeWordPress::$options, FakeWordPress::$log ) );
		self::assertStringNotContainsString( self::PHONE, $kept );
		self::assertStringNotContainsString( '87654321', $kept );
	}

	/**
	 * @return array<string, array{string, string|null}>
	 */
	public static function phones(): array {
		return array(
			'ten digits'            => array( '5512345678', '5512345678' ),
			'spaces and dashes'     => array( ' 55 1234-5678 ', '5512345678' ),
			'with the country code' => array( '+52 55 1234 5678', '5512345678' ),
			'dots and parentheses'  => array( '(55) 1234.5678', '5512345678' ),
			'nine digits'           => array( '551234567', null ),
			'eleven digits'         => array( '55123456789', null ),
			'another country'       => array( '+1 551 234 5678', null ),
			'letters'               => array( '55 1234 CODI', null ),
			'full-width digits'     => array( '５５１２３４５６７８', null ),
			'nothing'               => array( '', null ),
		);
	}

	#[DataProvider( 'phones' )]
	public function test_a_phone_is_ten_digits_or_it_is_not_a_phone( string $typed, ?string $phone ): void {
		self::assertSame( $phone, ChargeRoutes::phone( $typed ) );
	}

	public function test_a_phone_that_cannot_be_one_is_refused_before_the_backend_hears_of_it(): void {
		$request = self::request(
			array(
				'method' => 'push',
				'phone'  => '12345',
			)
		);

		self::assert_refused( 'invalid_phone', 400, ChargeRoutes::choose( $request ) );
		self::assert_refused( 'invalid_phone', 400, ChargeRoutes::choose( self::request( array( 'method' => 'push' ) ) ) );
		self::assertSame( array(), FakeWordPress::$requests );
	}

	public function test_a_payment_link_is_refused_unless_the_merchant_offers_it(): void {
		self::assert_refused( 'method_not_offered', 400, ChargeRoutes::choose( self::request( array( 'method' => 'link' ) ) ) );
		self::assert_refused( 'method_not_offered', 400, ChargeRoutes::choose( self::request( array( 'method' => 'card' ) ) ) );
		self::assertSame( array(), FakeWordPress::$requests );
	}

	public function test_a_payment_link_comes_back_to_this_orders_pages(): void {
		self::offer_payment_links();
		FakeWordPress::answer(
			200,
			cobro_inmediato_test_charge(
				array(
					'method'           => 'link',
					'qr_string'        => null,
					'payment_link_url' => 'https://pay.pey.mx/l/abc',
				)
			)
		);

		$view = self::shown( ChargeRoutes::choose( self::request( array( 'method' => 'link' ) ) ) );

		self::assertSame(
			array(
				'method'      => 'link',
				'success_url' => $this->order->get_checkout_order_received_url(),
				'back_url'    => $this->order->get_checkout_payment_url( true ),
			),
			self::sent()
		);
		self::assertSame( 'https://pay.pey.mx/l/abc', $view['payment_link_url'] );
	}

	public function test_an_order_without_a_charge_gets_one_with_the_method_chosen(): void {
		unset( $this->order->meta[ OrderCharges::META_CHARGE_ID ] );
		FakeWordPress::answer( 201, cobro_inmediato_test_charge() );

		$view = self::shown( ChargeRoutes::choose( self::request( array( 'method' => 'qr' ) ) ) );

		self::assertStringEndsWith( '/v1/charges', FakeWordPress::$requests[0]['url'] );
		self::assertSame( 'qr', self::sent()['method'] );
		self::assertSame( '150.00', self::sent()['amount'] );
		self::assertSame( 'pending', $view['status'] );
		self::assertSame( COBRO_INMEDIATO_TEST_CHARGE_ID, $this->order->meta[ OrderCharges::META_CHARGE_ID ] );
	}

	public function test_a_charge_that_comes_back_as_another_orders_is_not_shown(): void {
		FakeWordPress::answer( 200, cobro_inmediato_test_charge( array( 'order_id' => '1002' ) ) );

		self::assert_refused( 'unavailable', 503, ChargeRoutes::choose( self::request( array( 'method' => 'qr' ) ) ) );
	}

	/**
	 * @return array<string, array{string}>
	 */
	public static function refusals_for_the_buyer(): array {
		return array(
			'a request still on a phone'   => array( 'push_pending' ),
			'no attempts left'             => array( 'too_many_attempts' ),
			'another request is at Pey'    => array( 'charge_in_progress' ),
			'the charge changed meanwhile' => array( 'charge_changed' ),
		);
	}

	#[DataProvider( 'refusals_for_the_buyer' )]
	public function test_what_the_buyer_can_do_something_about_reaches_the_page_by_its_code( string $code ): void {
		FakeWordPress::answer( 409, array( 'error' => array( 'code' => $code ) ), array( 'retry-after' => '42' ) );

		$refusal = self::assert_refused( $code, 409, ChargeRoutes::choose( self::request( array( 'method' => 'qr' ) ) ) );

		self::assertSame( 42, $refusal->get_error_data()['retry_after'] );
		self::assertSame( array(), FakeWordPress::$log );
		self::assertCount( 1, FakeWordPress::$requests, 'A refused choice must not be sent again.' );
	}

	public function test_choosing_when_the_charge_just_ended_shows_how_it_ended(): void {
		FakeWordPress::answer( 409, array( 'error' => array( 'code' => 'charge_closed' ) ) );
		FakeWordPress::answer(
			200,
			cobro_inmediato_test_charge(
				array(
					'status'    => 'expired',
					'qr_string' => null,
				)
			)
		);

		$view = self::shown( ChargeRoutes::choose( self::request( array( 'method' => 'qr' ) ) ) );

		self::assertSame( 'expired', $view['status'] );
		self::assertSame( 'GET', FakeWordPress::$requests[1]['args']['method'] );
		self::assertSame( array( 'cancelled' ), $this->order->transitions );
	}

	public function test_an_order_that_no_longer_awaits_payment_gets_nothing_new_to_pay_with(): void {
		$paid                                       = new WC_Order( id: 3003, status: 'completed' );
		$paid->meta[ OrderCharges::META_CHARGE_ID ] = COBRO_INMEDIATO_TEST_CHARGE_ID;
		$unpaid_elsewhere                           = new WC_Order( id: 3004, status: 'processing' );
		FakeWordPress::$orders                      = array(
			3003 => $paid,
			3004 => $unpaid_elsewhere,
		);
		FakeWordPress::answer(
			200,
			cobro_inmediato_test_charge(
				array(
					'order_id'  => '3003',
					'status'    => 'paid',
					'qr_string' => null,
				)
			)
		);

		$with_charge    = self::shown(
			ChargeRoutes::choose(
				self::request(
					array(
						'order_id' => 3003,
						'method'   => 'qr',
					)
				)
			)
		);
		$without_charge = self::shown(
			ChargeRoutes::choose(
				self::request(
					array(
						'order_id' => 3004,
						'method'   => 'qr',
					)
				)
			)
		);

		self::assertSame( 'paid', $with_charge['status'] );
		self::assertSame( array( 'status' => 'none' ), $without_charge );
		self::assertCount( 1, FakeWordPress::$requests );
		self::assertSame( 'GET', FakeWordPress::$requests[0]['args']['method'] );
	}

	public function test_a_backend_that_cannot_be_reached_while_choosing_is_not_asked_twice(): void {
		FakeWordPress::$answers[] = new WP_Error();

		self::assert_refused( 'try_again', 503, ChargeRoutes::choose( self::request( array( 'method' => 'qr' ) ) ) );

		self::assertCount( 1, FakeWordPress::$requests );
	}

	// --- Caching -------------------------------------------------------------

	public function test_no_answer_of_these_routes_may_be_kept_by_a_cache(): void {
		$answer = new WP_REST_Response( array( 'status' => 'pending' ) );

		self::assertSame( $answer, ChargeRoutes::never_cache( $answer, null, self::request() ) );
		self::assertSame( 'no-store', $answer->headers['Cache-Control'] );
	}

	public function test_other_routes_are_left_alone(): void {
		$answer = new WP_REST_Response( array() );

		ChargeRoutes::never_cache( $answer, null, new WP_REST_Request( array(), '/wc/store/v1/cart' ) );

		self::assertSame( array(), $answer->headers );
	}
}
