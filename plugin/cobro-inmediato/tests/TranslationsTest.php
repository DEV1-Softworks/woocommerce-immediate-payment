<?php
/**
 * The translations that ship with the plugin say everything the code says.
 *
 * These tests read the plugin's own files: the code for its strings, the template, the
 * Mexican Spanish translation and its compiled form. A string added to the code without
 * running `make i18n` and translating it fails here, not in front of a buyer.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Tests;

use PHPUnit\Framework\TestCase;

final class TranslationsTest extends TestCase {

	private const DOMAIN    = 'cobro-inmediato';
	private const FUNCTIONS = array( '__', 'esc_html__', 'esc_attr__', 'esc_html_e', 'esc_attr_e', '_e' );

	private static function plugin(): string {
		return dirname( __DIR__ );
	}

	/**
	 * Every text the code passes to a translation function, and the three of the plugin's header.
	 *
	 * @return list<string>
	 */
	private static function strings_in_the_code(): array {
		$strings = array();
		$files   = new \RecursiveIteratorIterator( new \RecursiveDirectoryIterator( self::plugin() . '/src', \FilesystemIterator::SKIP_DOTS ) );
		foreach ( $files as $file ) {
			$tokens = array_values(
				array_filter(
					token_get_all( (string) file_get_contents( (string) $file ) ),
					static fn ( $token ): bool => ! is_array( $token ) || ! in_array( $token[0], array( T_WHITESPACE, T_COMMENT, T_DOC_COMMENT ), true )
				)
			);
			foreach ( $tokens as $index => $token ) {
				if ( ! is_array( $token ) || T_STRING !== $token[0] || ! in_array( $token[1], self::FUNCTIONS, true ) || '(' !== ( $tokens[ $index + 1 ] ?? null ) ) {
					continue;
				}
				$text   = $tokens[ $index + 2 ] ?? null;
				$domain = $tokens[ $index + 4 ] ?? null;
				self::assertIsArray( $text, "A translation function in $file is not called with a plain string." );
				self::assertSame( T_CONSTANT_ENCAPSED_STRING, $text[0], "A translation function in $file is not called with a plain string." );
				self::assertSame( ',', $tokens[ $index + 3 ] ?? null, "A translation in $file has no text domain." );
				self::assertIsArray( $domain );
				self::assertSame( "'" . self::DOMAIN . "'", $domain[1], "A translation in $file uses another text domain." );
				self::assertStringStartsWith( "'", $text[1], "A translatable string in $file is not in single quotes." );
				$strings[] = str_replace( array( "\\'", '\\\\' ), array( "'", '\\' ), substr( $text[1], 1, -1 ) );
			}
		}

		$header = (string) file_get_contents( self::plugin() . '/cobro-inmediato.php' );
		foreach ( array( 'Plugin Name', 'Description', 'Author' ) as $field ) {
			self::assertSame( 1, preg_match( '/^ \* ' . $field . ':\s+(.+)$/m', $header, $match ), "The plugin header has no $field." );
			$strings[] = trim( $match[1] );
		}

		$strings = array_values( array_unique( $strings ) );
		sort( $strings );
		return $strings;
	}

	/**
	 * The entries of a .po or .pot file, without its header.
	 *
	 * @return array<string, string> Each text and its translation.
	 */
	private static function entries_of( string $file ): array {
		$entries = array();
		$msgid   = null;
		$msgstr  = null;
		$into    = null;
		$lines   = preg_split( '/\R/', (string) file_get_contents( self::plugin() . '/languages/' . $file ) );
		foreach ( array_merge( is_array( $lines ) ? $lines : array(), array( '' ) ) as $line ) {
			if ( 1 === preg_match( '/^(msgid|msgstr) "(.*)"$/', $line, $match ) ) {
				$into  = $match[1];
				$$into = stripcslashes( $match[2] );
			} elseif ( null !== $into && 1 === preg_match( '/^"(.*)"$/', $line, $match ) ) {
				$$into .= stripcslashes( $match[1] );
			} elseif ( '' === trim( $line ) ) {
				if ( is_string( $msgid ) && '' !== $msgid ) {
					$entries[ $msgid ] = (string) $msgstr;
				}
				$msgid  = null;
				$msgstr = null;
				$into   = null;
			} else {
				self::assertStringStartsWith( '#', $line, "$file has a line these tests cannot read: plurals and contexts are not in use." );
			}
		}
		ksort( $entries );
		return $entries;
	}

	/**
	 * The entries of a compiled .mo file, without its header.
	 *
	 * @return array<string, string>
	 */
	private static function compiled( string $file ): array {
		$bytes = (string) file_get_contents( self::plugin() . '/languages/' . $file );
		$head  = unpack( 'Vmagic/Vrevision/Vcount/Voriginals/Vtranslations', $bytes );
		self::assertIsArray( $head );
		self::assertSame( 0x950412de, $head['magic'], "$file is not a little-endian .mo file." );

		$read    = static function ( int $table, int $index ) use ( $bytes ): string {
			$entry = unpack( 'Vlength/Voffset', $bytes, $table + 8 * $index );
			return is_array( $entry ) ? substr( $bytes, $entry['offset'], $entry['length'] ) : '';
		};
		$entries = array();
		for ( $index = 0; $index < $head['count']; $index++ ) {
			$original = $read( $head['originals'], $index );
			if ( '' !== $original ) {
				$entries[ $original ] = $read( $head['translations'], $index );
			}
		}
		ksort( $entries );
		return $entries;
	}

	/**
	 * @return list<string>
	 */
	private static function placeholders( string $text ): array {
		preg_match_all( '/%(?:\d+\$)?[sd]/', $text, $found );
		sort( $found[0] );
		return $found[0];
	}

	public function test_the_template_lists_exactly_the_strings_of_the_code(): void {
		self::assertSame(
			self::strings_in_the_code(),
			array_keys( self::entries_of( 'cobro-inmediato.pot' ) ),
			'The code and languages/cobro-inmediato.pot differ: run `make i18n`.'
		);
	}

	public function test_mexican_spanish_translates_every_string_and_no_other(): void {
		$translated = self::entries_of( 'cobro-inmediato-es_MX.po' );

		self::assertSame(
			self::strings_in_the_code(),
			array_keys( $translated ),
			'The code and languages/cobro-inmediato-es_MX.po differ: run `make i18n` and translate what is new.'
		);
		self::assertSame( array(), array_keys( $translated, '', true ), 'These strings have no translation.' );
	}

	public function test_a_translation_keeps_the_placeholders_of_its_text(): void {
		foreach ( self::entries_of( 'cobro-inmediato-es_MX.po' ) as $text => $translation ) {
			self::assertSame( self::placeholders( $text ), self::placeholders( $translation ), "The translation of \"$text\" changes its placeholders." );
		}
	}

	public function test_a_translation_keeps_the_names_that_must_not_be_translated(): void {
		foreach ( self::entries_of( 'cobro-inmediato-es_MX.po' ) as $text => $translation ) {
			foreach ( array( 'Cobro Inmediato', 'CoDi', 'Pey', 'whsec_', 'st_', 'wp-config.php', 'COBRO_INMEDIATO_', '/v1/pey/webhooks/', 'WordPress' ) as $name ) {
				self::assertSame( substr_count( $text, $name ), substr_count( $translation, $name ), "The translation of \"$text\" does not keep \"$name\"." );
			}
		}
	}

	public function test_the_compiled_translation_is_the_one_that_was_written(): void {
		self::assertSame(
			self::entries_of( 'cobro-inmediato-es_MX.po' ),
			self::compiled( 'cobro-inmediato-es_MX.mo' ),
			'languages/cobro-inmediato-es_MX.mo is not compiled from the .po next to it: run `make i18n`.'
		);
	}
}
