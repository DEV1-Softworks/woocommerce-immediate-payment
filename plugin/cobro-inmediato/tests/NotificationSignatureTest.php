<?php
/**
 * Telling a notification of the backend from anything else.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use CobroInmediato\Backend\NotificationSignature;
use PHPUnit\Framework\Attributes\DataProvider;
use PHPUnit\Framework\TestCase;

final class NotificationSignatureTest extends TestCase {

	/**
	 * The notification the backend's own tests send (backend/tests/handlers/test_notifier.py).
	 *
	 * @return array{secret: string, id: string, timestamp: string, signature: string, body: string}
	 */
	private static function vector(): array {
		$file   = dirname( __DIR__, 3 ) . '/backend/tests/vectors/notification.json';
		$vector = json_decode( (string) file_get_contents( $file ), true, 16, JSON_THROW_ON_ERROR );
		return array(
			'secret'    => $vector['notify_secret'],
			'id'        => $vector['headers']['webhook-id'],
			'timestamp' => $vector['headers']['webhook-timestamp'],
			'signature' => $vector['headers']['webhook-signature'],
			'body'      => $vector['body'],
		);
	}

	/**
	 * @param array<string, string> $changes
	 */
	private static function is_valid( array $changes = array(), ?int $now = null ): bool {
		$sent = $changes + self::vector();
		return NotificationSignature::is_valid(
			$sent['secret'],
			$sent['id'],
			$sent['timestamp'],
			$sent['signature'],
			$sent['body'],
			$now ?? (int) self::vector()['timestamp']
		);
	}

	public function test_what_the_backend_sends_is_verified(): void {
		self::assertTrue( self::is_valid() );
	}

	public function test_a_secret_without_its_prefix_verifies_the_same(): void {
		self::assertTrue( self::is_valid( array( 'secret' => substr( self::vector()['secret'], strlen( 'whsec_' ) ) ) ) );
	}

	/**
	 * @return array<string, array{array<string, string>}>
	 */
	public static function anything_else(): array {
		$vector = self::vector();
		return array(
			'another body'                    => array( array( 'body' => str_replace( '150.00', '1.00', $vector['body'] ) ) ),
			'the body with a space more'      => array( array( 'body' => $vector['body'] . ' ' ) ),
			'no body'                         => array( array( 'body' => '' ) ),
			'another id'                      => array( array( 'id' => str_replace( '.paid', '.expired', $vector['id'] ) ) ),
			'another timestamp'               => array( array( 'timestamp' => (string) ( (int) $vector['timestamp'] + 1 ) ) ),
			'another secret'                  => array( array( 'secret' => COBRO_INMEDIATO_TEST_NOTIFY_SECRET ) ),
			'the store secret'                => array( array( 'secret' => COBRO_INMEDIATO_TEST_STORE_SECRET ) ),
			'a secret that is not base64'     => array( array( 'secret' => 'whsec_not base64!' ) ),
			'no secret'                       => array( array( 'secret' => '' ) ),
			'no signature'                    => array( array( 'signature' => '' ) ),
			'the signature without a version' => array( array( 'signature' => substr( $vector['signature'], 3 ) ) ),
			'a version this does not know'    => array( array( 'signature' => 'v2,' . substr( $vector['signature'], 3 ) ) ),
			'a signature cut short'           => array( array( 'signature' => substr( $vector['signature'], 0, -4 ) ) ),
			'an id with a line break'         => array( array( 'id' => $vector['id'] . "\n" ) ),
			'an id with a space'              => array( array( 'id' => 'ch x.paid' ) ),
			'no id'                           => array( array( 'id' => '' ) ),
			'a timestamp that is not one'     => array( array( 'timestamp' => '1796407392.5' ) ),
			'a negative timestamp'            => array( array( 'timestamp' => '-1796407392' ) ),
			'no timestamp'                    => array( array( 'timestamp' => '' ) ),
		);
	}

	/**
	 * @param array<string, string> $changes
	 */
	#[DataProvider( 'anything_else' )]
	public function test_anything_else_is_not( array $changes ): void {
		self::assertFalse( self::is_valid( $changes ) );
	}

	public function test_a_notification_is_good_for_five_minutes_around_now(): void {
		$sent = (int) self::vector()['timestamp'];

		self::assertTrue( self::is_valid( now: $sent + 300 ) );
		self::assertTrue( self::is_valid( now: $sent - 300 ) );
		self::assertFalse( self::is_valid( now: $sent + 301 ), 'A notification replayed later must be refused.' );
		self::assertFalse( self::is_valid( now: $sent - 301 ) );
	}

	public function test_one_good_signature_among_several_is_enough(): void {
		$good = self::vector()['signature'];

		self::assertTrue( self::is_valid( array( 'signature' => 'v1,AAAA ' . $good ) ) );
		self::assertTrue( self::is_valid( array( 'signature' => $good . ' v1,AAAA' ) ) );
	}

	public function test_only_the_first_few_signatures_are_tried(): void {
		$good = self::vector()['signature'];

		self::assertFalse( self::is_valid( array( 'signature' => str_repeat( 'v1,AAAA ', 5 ) . $good ) ) );
	}
}
