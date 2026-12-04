<?php
/**
 * The message an admin action leaves for the next page.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Admin\Flash;
use FakeWordPress;
use PHPUnit\Framework\TestCase;

final class FlashTest extends TestCase {

	protected function setUp(): void {
		FakeWordPress::reset();
	}

	public function test_a_message_is_shown_once(): void {
		Flash::leave( 'connection', Flash::SUCCESS, 'Done.', array( 'backend_url' => 'https://api.example.com' ) );

		self::assertSame(
			array(
				'type' => Flash::SUCCESS,
				'text' => 'Done.',
				'keep' => array( 'backend_url' => 'https://api.example.com' ),
			),
			Flash::take( 'connection' )
		);
		self::assertNull( Flash::take( 'connection' ) );
		self::assertSame( array(), FakeWordPress::$transients );
	}

	public function test_it_is_only_for_the_user_who_acted(): void {
		Flash::leave( 'connection', Flash::ERROR, 'No.' );

		FakeWordPress::$user_id = 8;

		self::assertNull( Flash::take( 'connection' ) );
	}

	public function test_it_is_only_shown_where_it_belongs(): void {
		Flash::leave( 'order_1001', Flash::INFO, 'Waiting.' );

		self::assertNull( Flash::take( 'connection' ) );
		self::assertNull( Flash::take( 'order_1002' ) );
		self::assertNotNull( Flash::take( 'order_1001' ) );
	}

	public function test_something_else_stored_under_its_name_is_not_shown(): void {
		$name = array_key_first( self::left( 'connection' ) );

		foreach ( array(
			'text',
			array( 'type' => 'success' ),
			array(
				'type' => 'script',
				'text' => 'x',
			),
			array(
				'type' => 'error',
				'text' => array( 'x' ),
			),
		) as $stored ) {
			FakeWordPress::$transients[ $name ] = $stored;
			self::assertNull( Flash::take( 'connection' ) );
		}
	}

	public function test_only_text_is_kept_for_the_form(): void {
		$name                               = array_key_first( self::left( 'connection' ) );
		FakeWordPress::$transients[ $name ] = array(
			'type' => 'error',
			'text' => 'No.',
			'keep' => array(
				'backend_url' => 'https://api.example.com',
				'site_url'    => array( 'x' ),
			),
		);

		self::assertSame( array( 'backend_url' => 'https://api.example.com' ), Flash::take( 'connection' )['keep'] ?? null );
	}

	/**
	 * @return array<string, mixed>
	 */
	private static function left( string $scope ): array {
		Flash::leave( $scope, Flash::INFO, 'x' );
		return FakeWordPress::$transients;
	}
}
