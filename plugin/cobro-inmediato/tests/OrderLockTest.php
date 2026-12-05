<?php
/**
 * The lock that lets one request at a time close an order.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\OrderLock;
use FakeWordPress;
use PHPUnit\Framework\TestCase;

final class OrderLockTest extends TestCase {

	protected function setUp(): void {
		FakeWordPress::reset();
	}

	private static function name_in( string $query ): string {
		self::assertSame( 1, preg_match( "/'([^']+)'/", $query, $found ) );
		return $found[1];
	}

	public function test_taking_and_giving_back_name_the_same_lock(): void {
		self::assertTrue( OrderLock::acquire( 1001 ) );
		OrderLock::release( 1001 );

		self::assertCount( 2, FakeWordPress::$queries );
		self::assertStringStartsWith( 'SELECT GET_LOCK(', FakeWordPress::$queries[0] );
		self::assertStringStartsWith( 'SELECT RELEASE_LOCK(', FakeWordPress::$queries[1] );
		self::assertSame( self::name_in( FakeWordPress::$queries[0] ), self::name_in( FakeWordPress::$queries[1] ) );
	}

	public function test_the_name_fits_mysql_and_differs_by_order_and_by_site(): void {
		OrderLock::acquire( 1001 );
		OrderLock::acquire( 1002 );
		$GLOBALS['wpdb']->prefix = 'wp_2_';
		OrderLock::acquire( 1001 );

		$names = array_map( array( self::class, 'name_in' ), FakeWordPress::$queries );
		self::assertCount( 3, array_unique( $names ) );
		foreach ( $names as $name ) {
			self::assertLessThanOrEqual( 64, strlen( $name ) );
			self::assertStringStartsWith( 'cobro_inmediato_', $name );
		}
	}

	public function test_a_lock_someone_else_still_holds_is_not_taken(): void {
		FakeWordPress::$locks = array( '0' );

		self::assertFalse( OrderLock::acquire( 1001 ) );
	}

	public function test_a_database_without_named_locks_does_not_stop_a_payment(): void {
		FakeWordPress::$locks = array( null );

		self::assertTrue( OrderLock::acquire( 1001 ) );
	}
}
