<?php
/**
 * Stand-ins for the WordPress and WooCommerce functions the plugin calls.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

// phpcs:disable WordPress.NamingConventions.PrefixAllGlobals, Squiz.Commenting, Generic.Commenting, Universal.Files.SeparateFunctionsFromOO, Generic.Files.OneObjectStructurePerFile, WordPress.WP.AlternativeFunctions

/**
 * The state the fakes read and write. Reset before each test.
 */
final class FakeWordPress {

	/** @var array<string, mixed> */
	public static array $options = array();

	public static string $environment = 'production';

	/** @var list<array{url: string, args: array<string, mixed>}> */
	public static array $requests = array();

	/** @var list<array<string, mixed>|WP_Error> */
	public static array $answers = array();

	public static function reset(): void {
		self::$options     = array();
		self::$environment = 'production';
		self::$requests    = array();
		self::$answers     = array();
	}

	/**
	 * Queues the answer to the next HTTP request.
	 *
	 * @param array<string, string> $headers
	 */
	public static function answer( int $status, mixed $body, array $headers = array() ): void {
		self::$answers[] = array(
			'response' => array( 'code' => $status ),
			'body'     => is_string( $body ) ? $body : (string) json_encode( $body ),
			'headers'  => $headers,
		);
	}
}

final class WP_Error {
}

function wp_parse_url( string $url ): mixed {
	return parse_url( $url );
}

function wp_json_encode( mixed $value ): string|false {
	return json_encode( $value );
}

function __( string $text, string $domain = 'default' ): string {
	unset( $domain );
	return $text;
}

function esc_html__( string $text, string $domain = 'default' ): string {
	unset( $domain );
	return $text;
}

function esc_html( string $text ): string {
	return $text;
}

function apply_filters( string $hook, mixed $value, mixed ...$more ): mixed {
	unset( $hook, $more );
	return $value;
}

function wc_format_decimal( mixed $number, int $decimals ): string {
	return number_format( (float) $number, $decimals, '.', '' );
}

function get_option( string $name, mixed $fallback = false ): mixed {
	return FakeWordPress::$options[ $name ] ?? $fallback;
}

function update_option( string $name, mixed $value, bool $autoload = true ): bool {
	FakeWordPress::$options[ $name ]               = $value;
	FakeWordPress::$options[ $name . ':autoload' ] = $autoload;
	return true;
}

function delete_option( string $name ): bool {
	unset( FakeWordPress::$options[ $name ], FakeWordPress::$options[ $name . ':autoload' ] );
	return true;
}

function wp_get_environment_type(): string {
	return FakeWordPress::$environment;
}

function home_url(): string {
	return 'https://tienda.example/';
}

function untrailingslashit( string $text ): string {
	return rtrim( $text, '/' );
}

/**
 * @param array<string, mixed> $args
 * @return array<string, mixed>|WP_Error
 */
function wp_remote_request( string $url, array $args ): array|WP_Error {
	FakeWordPress::$requests[] = array(
		'url'  => $url,
		'args' => $args,
	);
	$answer                    = array_shift( FakeWordPress::$answers );
	if ( null === $answer ) {
		throw new LogicException( 'An HTTP request was sent that the test did not expect.' );
	}
	return $answer;
}

function is_wp_error( mixed $thing ): bool {
	return $thing instanceof WP_Error;
}

/** @param array<string, mixed> $response */
function wp_remote_retrieve_response_code( array $response ): int {
	return $response['response']['code'];
}

/** @param array<string, mixed> $response */
function wp_remote_retrieve_body( array $response ): string {
	return $response['body'];
}

/** @param array<string, mixed> $response */
function wp_remote_retrieve_header( array $response, string $name ): string {
	return $response['headers'][ $name ] ?? '';
}
