<?php
/**
 * What an administrator types is checked before it is used.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Backend\Address;
use PHPUnit\Framework\Attributes\DataProvider;
use PHPUnit\Framework\TestCase;

final class AddressTest extends TestCase {

	public function test_a_backend_address_is_reduced_to_its_origin(): void {
		self::assertSame( 'https://api.example.com', Address::backend_url( ' https://API.example.com/ ', false ) );
		self::assertSame( 'https://api.example.com:8443', Address::backend_url( 'https://api.example.com:8443', false ) );
	}

	/**
	 * @return array<string, array{string}>
	 */
	public static function addresses_that_are_refused(): array {
		return array(
			'plain http'        => array( 'http://api.example.com' ),
			'another scheme'    => array( 'ftp://api.example.com' ),
			'no scheme'         => array( 'api.example.com' ),
			'credentials'       => array( 'https://user:secret@api.example.com' ),
			'a path'            => array( 'https://api.example.com/v1' ),
			'a query'           => array( 'https://api.example.com/?x=1' ),
			'a fragment'        => array( 'https://api.example.com/#x' ),
			'a host with a tab' => array( "https://api.exa\tmple.com" ),
			'nothing'           => array( '' ),
		);
	}

	#[DataProvider( 'addresses_that_are_refused' )]
	public function test_anything_but_an_https_origin_is_refused( string $url ): void {
		self::assertNull( Address::backend_url( $url, false ) );
	}

	public function test_plain_http_is_only_for_development(): void {
		self::assertSame( 'http://backend:8787', Address::backend_url( 'http://backend:8787', true ) );
		self::assertNull( Address::backend_url( 'http://backend:8787', false ) );
	}

	public function test_the_store_id_is_the_first_part_of_an_onboarding_code(): void {
		$code = COBRO_INMEDIATO_TEST_STORE_ID . '.' . str_repeat( 'k', 43 );

		self::assertSame( COBRO_INMEDIATO_TEST_STORE_ID, Address::store_id_of_code( $code ) );
		self::assertNull( Address::store_id_of_code( COBRO_INMEDIATO_TEST_STORE_ID ) );
		self::assertNull( Address::store_id_of_code( $code . 'k' ) );
		self::assertNull( Address::store_id_of_code( 'st_XYZ.' . str_repeat( 'k', 43 ) ) );
		self::assertNull( Address::store_id_of_code( '' ) );
	}

	public function test_the_pey_webhook_url_needs_no_call_to_the_backend(): void {
		self::assertSame(
			'https://api.example.com/v1/pey/webhooks/' . COBRO_INMEDIATO_TEST_STORE_ID,
			Address::pey_webhook_url( 'https://api.example.com', COBRO_INMEDIATO_TEST_STORE_ID )
		);
	}
}
