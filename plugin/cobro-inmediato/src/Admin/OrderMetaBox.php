<?php
/**
 * The charge of an order, on the order's page in the admin.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato\Admin;

use CobroInmediato\Backend\BackendException;
use CobroInmediato\Backend\Charge;
use CobroInmediato\Connection;
use CobroInmediato\OrderCharges;
use CobroInmediato\Plugin;

defined( 'ABSPATH' ) || exit;

/**
 * Shows the merchant what the store knows of an order's charge, and lets them ask the
 * backend about it now instead of waiting for the next scheduled check.
 *
 * The box shows what is kept on the order. Asking is an action of its own, with its
 * capability check and nonce, and it goes through `OrderCharges::current()` like every
 * other way an order learns of its payment.
 */
final class OrderMetaBox {

	public const ACTION = 'cobro_inmediato_check_order';

	private const ID         = 'cobro-inmediato-charge';
	private const TIMEOUT    = 8;
	private const LOG_SOURCE = 'cobro-inmediato';

	/**
	 * Adds the box to the page of an order paid with this gateway.
	 *
	 * @param mixed $screen The screen: the order page's id with HPOS, the post type without.
	 * @param mixed $shown  The order, or its post where orders are still posts.
	 */
	public static function add( $screen, $shown = null ): void {
		$order = self::order_of( $shown );
		if ( null === $order || ! is_string( $screen ) || Plugin::GATEWAY_ID !== $order->get_payment_method() ) {
			return;
		}
		add_meta_box( self::ID, __( 'Cobro Inmediato', 'cobro-inmediato' ), array( self::class, 'render' ), $screen, 'side', 'high' );
	}

	/**
	 * Prints the box.
	 *
	 * @param mixed $shown The order, or its post where orders are still posts.
	 */
	public static function render( $shown ): void {
		$order = self::order_of( $shown );
		if ( null === $order ) {
			return;
		}
		$said = Flash::take( self::scope( $order->get_id() ) );
		if ( null !== $said ) {
			printf( '<div class="notice notice-%1$s inline"><p>%2$s</p></div>', esc_attr( $said['type'] ), esc_html( $said['text'] ) );
		}

		$facts = self::facts( $order, time() );
		if ( null === $facts ) {
			echo '<p>' . esc_html__( 'This order has no charge: the buyer did not get to the payment page.', 'cobro-inmediato' ) . '</p>';
			return;
		}

		echo '<p><strong>' . esc_html( $facts['headline'] ) . '</strong></p>';
		echo '<ul>';
		foreach ( $facts['rows'] as $label => $value ) {
			printf( '<li>%1$s<br><code>%2$s</code></li>', esc_html( $label ), esc_html( $value ) );
		}
		echo '</ul>';
		if ( $facts['can_check'] ) {
			printf(
				'<p><a class="button" href="%1$s">%2$s</a></p><p class="description">%3$s</p>',
				esc_url( self::check_url( $order->get_id() ) ),
				esc_html__( 'Check now', 'cobro-inmediato' ),
				esc_html__( 'Asks the backend for this charge and updates the order. It happens by itself every five minutes.', 'cobro-inmediato' )
			);
		}
	}

	/**
	 * What the box says about an order, or null when the order has no charge.
	 *
	 * @param \WC_Order $order The order.
	 * @param int       $now   The current time, in seconds since the epoch.
	 * @return array{headline: string, rows: array<string, string>, can_check: bool}|null
	 */
	public static function facts( \WC_Order $order, int $now ): ?array {
		$charge_id = $order->get_meta( OrderCharges::META_CHARGE_ID );
		if ( ! is_string( $charge_id ) || '' === $charge_id ) {
			return null;
		}
		$applied = $order->get_meta( OrderCharges::META_APPLIED );
		$applied = is_string( $applied ) ? $applied : '';
		$seen    = $order->get_meta( OrderCharges::META_STATUS );
		$status  = '' !== $applied ? $applied : ( is_string( $seen ) ? $seen : '' );

		$rows        = array( __( 'Charge', 'cobro-inmediato' ) => $charge_id );
		$transaction = $order->get_transaction_id();
		if ( '' !== $transaction ) {
			$rows[ __( 'Pey transaction', 'cobro-inmediato' ) ] = $transaction;
		}
		$expires_at = $order->get_meta( OrderCharges::META_EXPIRES_AT );
		$expires    = is_string( $expires_at ) ? strtotime( $expires_at ) : false;
		if ( '' === $applied && false !== $expires ) {
			$when  = (string) wp_date( get_option( 'date_format' ) . ' ' . get_option( 'time_format' ), $expires );
			$label = $expires > $now ? __( 'Can be paid until', 'cobro-inmediato' ) : __( 'Could be paid until', 'cobro-inmediato' );

			$rows[ $label ] = $when;
		}

		return array(
			'headline'  => self::headline( $status ),
			'rows'      => $rows,
			'can_check' => '' === $applied,
		);
	}

	/**
	 * A charge's status in words.
	 *
	 * @param string $status One of Charge::STATUS_*, or anything else for one not known.
	 */
	public static function headline( string $status ): string {
		switch ( $status ) {
			case Charge::STATUS_PAID:
				return __( 'Paid. Pey confirmed the payment.', 'cobro-inmediato' );
			case Charge::STATUS_EXPIRED:
				return __( 'Expired with no payment.', 'cobro-inmediato' );
			case Charge::STATUS_AMOUNT_MISMATCH:
				return __( 'A payment of another amount arrived. Review it in your Pey account.', 'cobro-inmediato' );
			case Charge::STATUS_FAILED:
				return __( 'The last way of paying could not be set up. The buyer can choose another.', 'cobro-inmediato' );
			case Charge::STATUS_PENDING:
				return __( 'Waiting for the payment.', 'cobro-inmediato' );
		}
		return __( 'Not known yet.', 'cobro-inmediato' );
	}

	/**
	 * The "Check now" link was followed.
	 */
	public static function handle_check(): void {
		$back = self::check();
		wp_safe_redirect( $back );
		exit;
	}

	/**
	 * Asks the backend for an order's charge and applies the answer to the order.
	 *
	 * @return string Where to send the administrator next: the order's page.
	 */
	public static function check(): string {
		if ( ! current_user_can( ConnectionActions::CAPABILITY ) ) {
			wp_die( esc_html__( 'You are not allowed to manage this store\'s payments.', 'cobro-inmediato' ), '', array( 'response' => 403 ) );
		}
		check_admin_referer( self::ACTION );

		$order_id = isset( $_GET['order_id'] ) ? absint( wp_unslash( $_GET['order_id'] ) ) : 0;
		$order    = wc_get_order( $order_id );
		if ( ! $order instanceof \WC_Order || Plugin::GATEWAY_ID !== $order->get_payment_method() ) {
			wp_die( esc_html__( 'That order is not one of this payment method.', 'cobro-inmediato' ), '', array( 'response' => 404 ) );
		}
		$scope = self::scope( $order->get_id() );
		$back  = $order->get_edit_order_url();

		$connection = Connection::current();
		if ( null === $connection ) {
			Flash::leave( $scope, Flash::ERROR, __( 'This store is not connected, so the charge cannot be checked.', 'cobro-inmediato' ) );
			return $back;
		}
		try {
			$charge = ( new OrderCharges( $connection->client() ) )->current( $order, self::TIMEOUT );
		} catch ( BackendException $error ) {
			wc_get_logger()->error(
				sprintf( 'Could not check the charge of order %d: the backend answered %d (%s).', $order->get_id(), $error->status, $error->error_code ),
				array( 'source' => self::LOG_SOURCE )
			);
			Flash::leave(
				$scope,
				Flash::ERROR,
				$error->is_temporary()
					? __( 'The backend could not be reached. Nothing was changed. Try again in a moment.', 'cobro-inmediato' )
					: __( 'The backend did not answer for this charge. Nothing was changed. Open the Cobro Inmediato page to check the connection.', 'cobro-inmediato' )
			);
			return $back;
		}

		if ( null === $charge ) {
			Flash::leave( $scope, Flash::INFO, __( 'This order has no charge.', 'cobro-inmediato' ) );
		} elseif ( $charge->is_open() ) {
			Flash::leave( $scope, Flash::INFO, __( 'Checked with the backend just now: nothing new.', 'cobro-inmediato' ) );
		} else {
			Flash::leave( $scope, Flash::SUCCESS, __( 'Checked with the backend just now: the charge is over, and the order is up to date.', 'cobro-inmediato' ) );
		}
		return $back;
	}

	/**
	 * The address of the "Check now" link of an order.
	 *
	 * @param int $order_id The order.
	 */
	private static function check_url( int $order_id ): string {
		return wp_nonce_url( admin_url( 'admin-post.php?action=' . self::ACTION . '&order_id=' . $order_id ), self::ACTION );
	}

	/**
	 * Where the result of checking an order is shown.
	 *
	 * @param int $order_id The order.
	 */
	private static function scope( int $order_id ): string {
		return 'order_' . $order_id;
	}

	/**
	 * The order a meta box is about.
	 *
	 * @param mixed $shown What WordPress or WooCommerce passed: an order, or the post of one.
	 */
	private static function order_of( $shown ): ?\WC_Order {
		if ( $shown instanceof \WP_Post ) {
			$shown = 'shop_order' === $shown->post_type ? wc_get_order( $shown->ID ) : null;
		}
		return $shown instanceof \WC_Order ? $shown : null;
	}
}
