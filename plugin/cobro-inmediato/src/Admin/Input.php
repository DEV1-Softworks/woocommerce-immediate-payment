<?php
/**
 * What an administrator typed into a form.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Admin;

defined( 'ABSPATH' ) || exit;

/**
 * Takes a credential from a form whole, or not at all.
 *
 * `sanitize_text_field()` is for text people read: it drops what looks like a tag or a
 * percent-encoded byte, and a credential changed that way fails later, far from the form.
 * A credential is checked instead and never altered beyond the spaces around it.
 */
final class Input {

	private const MAX_LENGTH = 512;

	/**
	 * A credential as it was pasted.
	 *
	 * @param mixed $raw The posted value, already unslashed.
	 * @return string|null The value without the spaces around it, empty when nothing was
	 *                     entered, or null when it holds what no credential holds: a space,
	 *                     a line break, a character outside printable ASCII, or too many.
	 */
	public static function credential( #[\SensitiveParameter] mixed $raw ): ?string {
		if ( ! is_string( $raw ) ) {
			return null;
		}
		$value = trim( $raw );
		if ( '' === $value ) {
			return '';
		}
		return 1 === preg_match( '/^[\x21-\x7e]{1,' . self::MAX_LENGTH . '}$/D', $value ) ? $value : null;
	}
}
