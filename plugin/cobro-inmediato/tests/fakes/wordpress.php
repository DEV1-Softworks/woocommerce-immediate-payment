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

	/** @var array<int, WC_Order> The orders wc_get_order() finds. */
	public static array $orders = array();

	/** @var list<string> Every query sent to the database. */
	public static array $queries = array();

	/** @var list<string|null> What the next GET_LOCK() queries answer. Taken ('1') when empty. */
	public static array $locks = array();

	/** @var list<string> Every line written to WooCommerce's log. */
	public static array $log = array();

	/** @var array<string, array<string, mixed>> The REST routes registered, by namespace and route. */
	public static array $routes = array();

	/** @var array<string, array{at: int, interval: string}> The events on WP-Cron's schedule, by hook. */
	public static array $cron = array();

	/** @var list<array<string, mixed>> The arguments of every wc_get_orders() call. */
	public static array $order_queries = array();

	/** Whether the current user has whatever capability is asked for. */
	public static bool $can = true;

	/** Whether the request carries a valid nonce. */
	public static bool $nonce_valid = true;

	/** @var list<string> Every capability and nonce action that was checked, in order. */
	public static array $checked = array();

	public static int $user_id = 7;

	/** @var array<string, mixed> */
	public static array $transients = array();

	public static function reset(): void {
		self::$options       = array();
		self::$environment   = 'production';
		self::$requests      = array();
		self::$answers       = array();
		self::$orders        = array();
		self::$queries       = array();
		self::$locks         = array();
		self::$log           = array();
		self::$routes        = array();
		self::$cron          = array();
		self::$order_queries = array();
		self::$can           = true;
		self::$nonce_valid   = true;
		self::$checked       = array();
		self::$user_id       = 7;
		self::$transients    = array();
		$GLOBALS['wpdb']     = new FakeDatabase(); // phpcs:ignore WordPress.WP.GlobalVariablesOverride.Prohibited -- There is no WordPress here: this is the stand-in.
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

/**
 * What wp_die() does here instead of ending the process.
 */
final class FakeDeath extends RuntimeException {
}

final class WP_Error {

	public function __construct( private string $code = '', private string $message = '', private mixed $data = null ) {
	}

	public function get_error_code(): string {
		return $this->code;
	}

	public function get_error_message(): string {
		return $this->message;
	}

	public function get_error_data(): mixed {
		return $this->data;
	}
}

class WP_HTTP_Response {

	/** @var array<string, string> */
	public array $headers = array();

	public function __construct( public mixed $data = null, public int $status = 200 ) {
	}

	public function get_data(): mixed {
		return $this->data;
	}

	public function get_status(): int {
		return $this->status;
	}

	public function header( string $name, string $value ): void {
		$this->headers[ $name ] = $value;
	}
}

final class WP_REST_Response extends WP_HTTP_Response {
}

final class WP_REST_Request {

	/**
	 * @param array<string, mixed>  $params
	 * @param array<string, string> $headers
	 */
	public function __construct(
		private array $params = array(),
		private string $route = '',
		private string $method = 'GET',
		private string $body = '',
		private array $headers = array()
	) {
	}

	public function get_param( string $name ): mixed {
		return $this->params[ $name ] ?? null;
	}

	public function get_method(): string {
		return $this->method;
	}

	public function get_body(): string {
		return $this->body;
	}

	public function get_header( string $name ): ?string {
		return $this->headers[ $name ] ?? null;
	}

	public function get_route(): string {
		return $this->route;
	}
}

/**
 * The database, as far as a named lock goes.
 */
final class FakeDatabase {

	public string $prefix = 'wp_';

	public function prepare( string $query, mixed ...$values ): string {
		return vsprintf( str_replace( '%s', "'%s'", $query ), $values );
	}

	public function get_var( string $query ): ?string {
		FakeWordPress::$queries[] = $query;
		if ( str_contains( $query, 'GET_LOCK' ) && array() !== FakeWordPress::$locks ) {
			return array_shift( FakeWordPress::$locks );
		}
		return '1';
	}
}

final class FakeLogger {

	/** @param array<string, mixed> $context */
	public function error( string $message, array $context = array() ): void {
		FakeWordPress::$log[] = ( $context['source'] ?? '' ) . ': ' . $message;
	}

	/** @param array<string, mixed> $context */
	public function warning( string $message, array $context = array() ): void {
		FakeWordPress::$log[] = ( $context['source'] ?? '' ) . ': ' . $message;
	}
}

function wc_get_logger(): FakeLogger {
	return new FakeLogger();
}

function wc_get_order( mixed $id ): WC_Order|false {
	return is_int( $id ) && isset( FakeWordPress::$orders[ $id ] ) ? FakeWordPress::$orders[ $id ] : false;
}

/**
 * @param array<string, mixed> $query
 * @return list<WC_Order>
 */
function wc_get_orders( array $query ): array {
	FakeWordPress::$order_queries[] = $query;
	return array_values( FakeWordPress::$orders );
}

function wp_next_scheduled( string $hook ): int|false {
	return FakeWordPress::$cron[ $hook ]['at'] ?? false;
}

function wp_schedule_event( int $at, string $interval, string $hook ): bool {
	FakeWordPress::$cron[ $hook ] = array(
		'at'       => $at,
		'interval' => $interval,
	);
	return true;
}

function wp_clear_scheduled_hook( string $hook ): int {
	unset( FakeWordPress::$cron[ $hook ] );
	return 1;
}

/** @param array<string, mixed> $args */
function register_rest_route( string $route_namespace, string $route, array $args ): bool {
	FakeWordPress::$routes[ $route_namespace . $route ] = $args;
	return true;
}

function add_filter( string $hook, callable $callback, int $priority = 10, int $accepted = 1 ): bool {
	unset( $hook, $callback, $priority, $accepted );
	return true;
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

function current_user_can( string $capability ): bool {
	FakeWordPress::$checked[] = 'can:' . $capability;
	return FakeWordPress::$can;
}

function check_admin_referer( string $action ): int {
	FakeWordPress::$checked[] = 'nonce:' . $action;
	if ( ! FakeWordPress::$nonce_valid ) {
		throw new FakeDeath( 'The link you followed has expired.', 403 );
	}
	return 1;
}

/** @param array<string, mixed> $args */
function wp_die( string $message = '', string $title = '', array $args = array() ): never {
	unset( $title );
	throw new FakeDeath( $message, (int) ( $args['response'] ?? 500 ) );
}

function wp_unslash( mixed $value ): mixed {
	return is_string( $value ) ? stripslashes( $value ) : $value;
}

function sanitize_text_field( mixed $text ): string {
	return is_string( $text ) ? trim( (string) preg_replace( '/[\r\n\t ]+/', ' ', strip_tags( $text ) ) ) : '';
}

function absint( mixed $value ): int {
	return abs( (int) $value );
}

function get_current_user_id(): int {
	return FakeWordPress::$user_id;
}

function set_transient( string $name, mixed $value, int $seconds = 0 ): bool {
	unset( $seconds );
	FakeWordPress::$transients[ $name ] = $value;
	return true;
}

function get_transient( string $name ): mixed {
	return FakeWordPress::$transients[ $name ] ?? false;
}

function delete_transient( string $name ): bool {
	unset( FakeWordPress::$transients[ $name ] );
	return true;
}

function admin_url( string $path = '' ): string {
	return 'https://tienda.example/wp-admin/' . $path;
}

function wp_date( string $format, ?int $timestamp = null ): string|false {
	return gmdate( $format, $timestamp );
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
