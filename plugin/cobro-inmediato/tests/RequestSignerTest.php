<?php
/**
 * The signature of a store request must be the one the backend verifies.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Backend\RequestSigner;
use PHPUnit\Framework\TestCase;

final class RequestSignerTest extends TestCase {

	/**
	 * The vector the backend's own tests reproduce (docs/store-api.md).
	 *
	 * @return array<string, mixed>
	 */
	private static function vector(): array {
		$file = dirname( __DIR__, 3 ) . '/backend/tests/vectors/store-request.json';
		return json_decode( (string) file_get_contents( $file ), true, 16, JSON_THROW_ON_ERROR );
	}

	public function test_it_reproduces_the_vector_shared_with_the_backend(): void {
		$vector = self::vector();
		$signer = new RequestSigner( $vector['store_id'], $vector['store_secret'] );

		$headers = $signer->headers(
			$vector['method'],
			$vector['path'],
			$vector['body'],
			$vector['headers']['webhook-id'],
			(int) $vector['headers']['webhook-timestamp']
		);

		self::assertSame( $vector['headers'], $headers );
	}

	public function test_a_secret_without_its_prefix_signs_the_same(): void {
		$vector = self::vector();
		$signer = new RequestSigner( $vector['store_id'], substr( $vector['store_secret'], strlen( 'whsec_' ) ) );

		$headers = $signer->headers( 'POST', '/v1/charges', $vector['body'], $vector['headers']['webhook-id'], 1796400000 );

		self::assertSame( $vector['headers']['webhook-signature'], $headers['webhook-signature'] );
	}

	public function test_the_method_the_path_and_the_body_are_all_signed(): void {
		$signer = new RequestSigner( COBRO_INMEDIATO_TEST_STORE_ID, COBRO_INMEDIATO_TEST_STORE_SECRET );
		$sign   = static fn ( string $method, string $path, string $body ): string =>
			$signer->headers( $method, $path, $body, 'req_0123456789abcdef', 1796400000 )['webhook-signature'];

		$signatures = array(
			$sign( 'POST', '/v1/charges', '{"a":1}' ),
			$sign( 'PUT', '/v1/charges', '{"a":1}' ),
			$sign( 'POST', '/v1/charges/x', '{"a":1}' ),
			$sign( 'POST', '/v1/charges', '{"a":2}' ),
		);

		self::assertCount( 4, array_unique( $signatures ) );
	}

	public function test_a_request_without_a_body_signs_the_hash_of_nothing(): void {
		$signer = new RequestSigner( COBRO_INMEDIATO_TEST_STORE_ID, COBRO_INMEDIATO_TEST_STORE_SECRET );

		$headers = $signer->headers( 'GET', '/v1/stores/' . COBRO_INMEDIATO_TEST_STORE_ID );

		self::assertSame( hash( 'sha256', '' ), $headers['cobro-content-sha256'] );
		self::assertSame( COBRO_INMEDIATO_TEST_STORE_ID, $headers['cobro-store-id'] );
	}

	public function test_every_request_gets_an_id_of_its_own_and_the_current_time(): void {
		$signer = new RequestSigner( COBRO_INMEDIATO_TEST_STORE_ID, COBRO_INMEDIATO_TEST_STORE_SECRET );

		$first  = $signer->headers( 'GET', '/v1/x' );
		$second = $signer->headers( 'GET', '/v1/x' );

		self::assertMatchesRegularExpression( '/^[A-Za-z0-9_.-]{16,128}$/', $first['webhook-id'] );
		self::assertNotSame( $first['webhook-id'], $second['webhook-id'] );
		self::assertEqualsWithDelta( time(), (int) $first['webhook-timestamp'], 2 );
	}

	public function test_a_secret_that_is_not_base64_is_refused_without_being_quoted(): void {
		$signer = new RequestSigner( COBRO_INMEDIATO_TEST_STORE_ID, 'whsec_not base64 at all!' );

		try {
			$signer->headers( 'GET', '/v1/x' );
			self::fail( 'An invalid secret signed a request.' );
		} catch ( \RuntimeException $error ) {
			self::assertStringNotContainsString( 'not base64', $error->getMessage() );
		}
	}
}
