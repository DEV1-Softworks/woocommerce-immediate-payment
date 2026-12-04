<?php
/**
 * A credential typed into a form is taken whole or not at all.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Admin\Input;
use PHPUnit\Framework\Attributes\DataProvider;
use PHPUnit\Framework\TestCase;

final class InputTest extends TestCase {

	public function test_a_credential_is_taken_as_it_was_pasted(): void {
		$odd = 'sk%2Flive<b>+/=\'"\\~!';

		self::assertSame( $odd, Input::credential( $odd ) );
	}

	public function test_the_spaces_and_line_breaks_around_it_are_dropped(): void {
		self::assertSame( 'whsec_abc', Input::credential( "  whsec_abc\r\n" ) );
	}

	public function test_nothing_entered_is_empty_not_refused(): void {
		self::assertSame( '', Input::credential( '' ) );
		self::assertSame( '', Input::credential( "  \n" ) );
	}

	/**
	 * @return array<string, array{mixed}>
	 */
	public static function not_credentials(): array {
		return array(
			'a space inside'      => array( 'abc def' ),
			'a line break inside' => array( "abc\ndef" ),
			'a tab inside'        => array( "abc\tdef" ),
			'a null byte'         => array( "abc\0def" ),
			'not ASCII'           => array( 'clavé' ),
			'too long'            => array( str_repeat( 'a', 513 ) ),
			'an array'            => array( array( 'abc' ) ),
			'nothing at all'      => array( null ),
		);
	}

	#[DataProvider( 'not_credentials' )]
	public function test_what_no_credential_holds_is_refused_not_repaired( mixed $raw ): void {
		self::assertNull( Input::credential( $raw ) );
	}

	public function test_the_longest_credential_the_backend_takes_is_accepted(): void {
		self::assertSame( 512, strlen( (string) Input::credential( str_repeat( 'a', 512 ) ) ) );
	}
}
