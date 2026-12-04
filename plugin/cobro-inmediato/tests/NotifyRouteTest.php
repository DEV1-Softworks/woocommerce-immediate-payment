<?php
/**
 * The receiver of the backend's notifications: verified first, read afterwards.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Connection;
use CobroInmediato\OrderCharges;
use CobroInmediato\Rest\NotifyRoute;
use FakeWordPress;
use PHPUnit\Framework\Attributes\DataProvider;
use PHPUnit\Framework\TestCase;
use WC_Order;
use WP_REST_Request;
use WP_REST_Response;

final class NotifyRouteTest extends TestCase {

	private const ROUTE = '/cobro-inmediato/v1/notify';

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

	private static function body(): string {
		return (string) json_encode(
			array(
				'type'           => 'charge.paid',
				'charge_id'      => COBRO_INMEDIATO_TEST_CHARGE_ID,
				'order_id'       => '1001',
				'order_key_hash' => hash( 'sha256', 'wc_order_abcDEF123' ), // gitleaks:allow -- a made-up order key.
				'status'         => 'paid',
				'amount'         => '150.00',
			)
		);
	}

	/**
	 * A delivery signed the way the backend signs, unless the test says otherwise.
	 *
	 * @param array<string, string|null> $headers Headers to replace; null removes one.
	 */
	private static function delivery( ?string $body = null, array $headers = array(), string $secret = COBRO_INMEDIATO_TEST_NOTIFY_SECRET, ?int $sent_at = null ): WP_REST_Request {
		$body    ??= self::body();
		$id        = COBRO_INMEDIATO_TEST_CHARGE_ID . '.paid';
		$timestamp = (string) ( $sent_at ?? time() );
		$key       = (string) base64_decode( substr( $secret, strlen( 'whsec_' ) ), true );
		$signed    = array(
			'webhook-id'        => $id,
			'webhook-timestamp' => $timestamp,
			'webhook-signature' => 'v1,' . base64_encode( hash_hmac( 'sha256', $id . '.' . $timestamp . '.' . $body, $key, true ) ),
		);
		$sent      = array_filter( $headers + $signed, static fn ( ?string $value ): bool => null !== $value );
		return new WP_REST_Request( array(), self::ROUTE, 'POST', $body, $sent );
	}

	private static function backend_says_paid(): void {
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
	}

	public function test_the_route_is_registered_and_taken_before_wordpress_reads_the_body(): void {
		NotifyRoute::register();

		$route = FakeWordPress::$routes[ 'cobro-inmediato/v1' . NotifyRoute::ROUTE ];
		self::assertSame( 'POST', $route['methods'] );
		self::assertSame( array( NotifyRoute::class, 'receive' ), $route['callback'] );
	}

	public function test_a_verified_notification_is_confirmed_with_the_backend_and_applied(): void {
		self::backend_says_paid();

		$answer = NotifyRoute::receive( self::delivery() );

		self::assertSame( 200, $answer->get_status() );
		self::assertSame( array( 'result' => 'done' ), $answer->get_data() );
		self::assertSame( 'no-store', $answer->headers['Cache-Control'] );
		self::assertSame( array( 'processing' ), $this->order->transitions );
	}

	public function test_the_same_delivery_twice_changes_the_order_once(): void {
		self::backend_says_paid();
		self::backend_says_paid();

		$first  = NotifyRoute::receive( self::delivery() );
		$second = NotifyRoute::receive( self::delivery() );

		self::assertSame( array( 200, 200 ), array( $first->get_status(), $second->get_status() ) );
		self::assertSame( array( 'processing' ), $this->order->transitions );
	}

	/**
	 * @return array<string, array{WP_REST_Request}>
	 */
	public static function deliveries_that_are_not_the_backends(): array {
		$other = self::delivery( str_replace( '1001', '1002', self::body() ) );
		return array(
			'no signature'                        => array( self::delivery( headers: array( 'webhook-signature' => null ) ) ),
			'no id'                               => array( self::delivery( headers: array( 'webhook-id' => null ) ) ),
			'no timestamp'                        => array( self::delivery( headers: array( 'webhook-timestamp' => null ) ) ),
			'no headers at all'                   => array( new WP_REST_Request( array(), self::ROUTE, 'POST', self::body() ) ),
			'signed with another secret'          => array( self::delivery( secret: 'whsec_' . base64_encode( 'someone-else' ) ) ),
			'signed with the store secret'        => array( self::delivery( secret: COBRO_INMEDIATO_TEST_STORE_SECRET ) ),
			'the signature of another body'       => array( self::delivery( headers: array( 'webhook-signature' => (string) $other->get_header( 'webhook-signature' ) ) ) ),
			'the signature of another id'         => array( self::delivery( headers: array( 'webhook-id' => COBRO_INMEDIATO_TEST_CHARGE_ID . '.expired' ) ) ),
			'sent ten minutes ago'                => array( self::delivery( sent_at: time() - 600 ) ),
			'sent ten minutes from now'           => array( self::delivery( sent_at: time() + 600 ) ),
			'a body that is not json, unsigned'   => array( new WP_REST_Request( array(), self::ROUTE, 'POST', '{"type":' ) ),
			'a body larger than any notification' => array( self::delivery( self::body() . str_repeat( ' ', 20000 ) ) ),
		);
	}

	#[DataProvider( 'deliveries_that_are_not_the_backends' )]
	public function test_anything_not_verified_gets_a_401_and_touches_nothing( WP_REST_Request $request ): void {
		$answer = NotifyRoute::receive( $request );

		self::assertSame( 401, $answer->get_status() );
		self::assertSame( array( 'result' => 'not_verified' ), $answer->get_data() );
		self::assertSame( array(), FakeWordPress::$requests, 'The backend must not be asked about an unverified notification.' );
		self::assertSame( array(), $this->order->transitions );
		self::assertSame( array( OrderCharges::META_CHARGE_ID => COBRO_INMEDIATO_TEST_CHARGE_ID ), $this->order->meta );
	}

	public function test_a_store_that_is_not_connected_verifies_nothing(): void {
		FakeWordPress::$options = array();

		self::assertSame( 401, NotifyRoute::receive( self::delivery() )->get_status() );
	}

	public function test_a_signed_body_that_is_not_a_notification_is_a_400(): void {
		self::assertSame( 400, NotifyRoute::receive( self::delivery( 'not json' ) )->get_status() );
		self::assertSame( 400, NotifyRoute::receive( self::delivery( '"text"' ) )->get_status() );
		self::assertSame( 400, NotifyRoute::receive( self::delivery( '{"type":"charge.paid"}' ) )->get_status() );
		self::assertSame( array(), FakeWordPress::$requests );
	}

	public function test_a_notification_about_nothing_this_store_has_ends_the_matter(): void {
		$answer = NotifyRoute::receive( self::delivery( str_replace( '"1001"', '"4040"', self::body() ) ) );

		self::assertSame( 200, $answer->get_status() );
		self::assertSame( array( 'result' => 'ignored' ), $answer->get_data() );
	}

	public function test_a_notification_that_cannot_be_confirmed_now_is_asked_for_again(): void {
		FakeWordPress::answer( 503, array( 'message' => 'Service Unavailable' ) );

		$answer = NotifyRoute::receive( self::delivery() );

		self::assertSame( 503, $answer->get_status() );
		self::assertSame( array(), $this->order->transitions );
	}

	public function test_no_secret_reaches_an_answer_or_a_log(): void {
		FakeWordPress::answer( 503, array() );
		$answers = array(
			NotifyRoute::receive( self::delivery() ),
			NotifyRoute::receive( self::delivery( headers: array( 'webhook-signature' => 'v1,AAAA' ) ) ),
		);

		$seen = (string) json_encode( array( array_map( static fn ( WP_REST_Response $a ): mixed => $a->get_data(), $answers ), FakeWordPress::$log ) );
		self::assertStringNotContainsString( 'whsec_', $seen );
		self::assertStringNotContainsString( substr( COBRO_INMEDIATO_TEST_NOTIFY_SECRET, 6 ), $seen );
	}

	// --- Ahead of WordPress's own reading of the body -------------------------

	public function test_a_notification_is_taken_at_rest_pre_dispatch(): void {
		self::backend_says_paid();

		$answer = NotifyRoute::intercept( null, null, self::delivery() );

		self::assertInstanceOf( WP_REST_Response::class, $answer );
		self::assertSame( 200, $answer->get_status() );
	}

	public function test_a_trailing_slash_is_the_same_route(): void {
		$request = self::delivery();
		$slashed = new WP_REST_Request( array(), self::ROUTE . '/', 'POST', $request->get_body(), array( 'webhook-id' => 'x' ) );

		self::assertInstanceOf( WP_REST_Response::class, NotifyRoute::intercept( null, null, $slashed ) );
	}

	public function test_other_requests_pass_through_untouched(): void {
		$earlier = new WP_REST_Response( array( 'from' => 'another plugin' ) );

		self::assertNull( NotifyRoute::intercept( null, null, new WP_REST_Request( array(), '/wc/store/v1/cart', 'POST' ) ) );
		self::assertNull( NotifyRoute::intercept( null, null, new WP_REST_Request( array(), self::ROUTE, 'GET' ) ) );
		self::assertNull( NotifyRoute::intercept( null, null, new WP_REST_Request( array(), '/cobro-inmediato/v1/notify/more', 'POST' ) ) );
		self::assertSame( $earlier, NotifyRoute::intercept( $earlier, null, self::delivery() ) );
		self::assertSame( array(), FakeWordPress::$requests );
	}
}
