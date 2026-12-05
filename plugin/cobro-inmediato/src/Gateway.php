<?php
/**
 * The WooCommerce payment gateway.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

namespace CobroInmediato;

use CobroInmediato\Backend\BackendException;
use CobroInmediato\Backend\Charge;

defined( 'ABSPATH' ) || exit;

/**
 * Instant CoDi payments, charged through the store's backend.
 *
 * Placing an order asks the backend for the order's charge and sends the buyer to the
 * order's payment page. The gateway never talks to Pey and holds no Pey credential.
 */
final class Gateway extends \WC_Payment_Gateway {

	/** Pey's limit for one charge, in pesos. */
	public const MAX_AMOUNT = 1000000;

	private const LOG_SOURCE = 'cobro-inmediato';

	/**
	 * Constructor.
	 */
	public function __construct() {
		$this->id                 = Plugin::GATEWAY_ID;
		$this->method_title       = __( 'Cobro Inmediato', 'cobro-inmediato' );
		$this->method_description = __( 'Instant CoDi payments: a QR code, a request sent to the buyer\'s phone or a payment link. The order is completed as soon as the payment is confirmed.', 'cobro-inmediato' );
		$this->has_fields         = false;
		$this->supports           = array( 'products' );
		$this->max_amount         = self::MAX_AMOUNT;

		$this->init_form_fields();
		$this->init_settings();
		$this->title       = (string) $this->get_option( 'title' );
		$this->description = (string) $this->get_option( 'description' );

		add_action( 'woocommerce_update_options_payment_gateways_' . $this->id, array( $this, 'save_settings' ) );
	}

	/**
	 * Saves the settings the administrator submitted. WooCommerce checks the nonce and the capability first.
	 */
	public function save_settings(): void {
		$this->process_admin_options();
	}

	/**
	 * The settings of the payment method.
	 */
	public function init_form_fields(): void {
		$this->form_fields = array(
			'connection'   => array(
				'type'        => 'title',
				'title'       => __( 'Connection', 'cobro-inmediato' ),
				'description' => $this->connection_summary(),
			),
			'enabled'      => array(
				'type'    => 'checkbox',
				'title'   => __( 'Enable/Disable', 'cobro-inmediato' ),
				'label'   => __( 'Offer CoDi payments at checkout', 'cobro-inmediato' ),
				'default' => 'no',
			),
			'title'        => array(
				'type'        => 'text',
				'title'       => __( 'Title', 'cobro-inmediato' ),
				'description' => __( 'The name of the payment method at checkout.', 'cobro-inmediato' ),
				'default'     => __( 'Pay with CoDi', 'cobro-inmediato' ),
				'desc_tip'    => true,
			),
			'description'  => array(
				'type'        => 'textarea',
				'title'       => __( 'Description', 'cobro-inmediato' ),
				'description' => __( 'What the buyer reads under the title at checkout.', 'cobro-inmediato' ),
				'default'     => __( 'Pay instantly from your banking app: scan a QR code or approve the request sent to your phone.', 'cobro-inmediato' ),
				'desc_tip'    => true,
			),
			'payment_link' => array(
				'type'        => 'checkbox',
				'title'       => __( 'Payment link', 'cobro-inmediato' ),
				'label'       => __( 'Also let the buyer pay through a payment link', 'cobro-inmediato' ),
				'description' => __( 'Off by default, for two reasons. A payment link can be paid by card if your Pey account accepts cards, and Pey may add a fee. And a link never expires at Pey: it can still be paid after its order was cancelled. Such a payment never completes an order; it is reported to you and refunding it is up to you.', 'cobro-inmediato' ),
				'default'     => 'no',
			),
		);
	}

	/**
	 * Whether the method still needs setting up before it can be enabled.
	 */
	public function needs_setup(): bool {
		return null === Connection::current();
	}

	/**
	 * Whether the method can be offered: enabled, connected, in pesos and within Pey's limit.
	 */
	public function is_available(): bool {
		return parent::is_available()
			&& 'MXN' === get_woocommerce_currency()
			&& null !== Connection::current();
	}

	/**
	 * Asks for the order's charge and sends the buyer to pay it.
	 *
	 * @param int $order_id The order being placed.
	 * @return array{result: string, redirect: string}
	 * @throws \Exception With a message for the buyer when the order cannot be paid this way right now.
	 */
	public function process_payment( $order_id ): array {
		$order      = wc_get_order( $order_id );
		$connection = Connection::current();
		if ( ! $order instanceof \WC_Order || null === $connection ) {
			throw new \Exception( esc_html( $this->unavailable() ) );
		}

		$charges = new OrderCharges( $connection->client() );
		try {
			$charge = $this->charge_of( $charges, $order );
		} catch ( BackendException $error ) {
			wc_get_logger()->error(
				sprintf( 'No charge for order %d: the backend answered %d (%s).', $order->get_id(), $error->status, $error->error_code ),
				array( 'source' => self::LOG_SOURCE )
			);
			throw new \Exception( esc_html( $this->message_for( $error ) ) );
		}

		switch ( $charge->status ) {
			case Charge::STATUS_PAID:
				return array(
					'result'   => 'success',
					'redirect' => $this->get_return_url( $order ),
				);
			case Charge::STATUS_EXPIRED:
				// The order was cancelled with its charge. Placing the order again creates a new one.
				throw new \Exception( esc_html__( 'The time to pay this order ran out and it was cancelled. Please place your order again.', 'cobro-inmediato' ) );
			case Charge::STATUS_AMOUNT_MISMATCH:
				throw new \Exception( esc_html__( 'We received a payment for this order with a different amount. The store is reviewing it and will contact you.', 'cobro-inmediato' ) );
			default:
				return array(
					'result'   => 'success',
					'redirect' => $order->get_checkout_payment_url( true ),
				);
		}
	}

	/**
	 * The order's charge, applied to the order.
	 *
	 * WooCommerce can submit the same order again with another total (the buyer went back
	 * and changed the cart). The backend refuses that: the order has its charge, and a
	 * charge is never replaced. Then the charge the order has decides: if it is over, the
	 * order goes with it and the buyer starts again; if it is still open, the buyer is told.
	 *
	 * @param OrderCharges $charges The store's charges.
	 * @param \WC_Order    $order   The order being placed.
	 * @throws BackendException When there is no charge to go on with.
	 */
	private function charge_of( OrderCharges $charges, \WC_Order $order ): Charge {
		try {
			return $charges->open( $order );
		} catch ( BackendException $error ) {
			if ( 'order_conflict' !== $error->error_code ) {
				throw $error;
			}
			$existing = $charges->current( $order );
			if ( null === $existing || $existing->is_open() ) {
				throw $error;
			}
			return $existing;
		}
	}

	/**
	 * What to tell the buyer when the backend did not give a charge.
	 *
	 * @param BackendException $error What went wrong.
	 */
	private function message_for( BackendException $error ): string {
		if ( 'order_conflict' === $error->error_code ) {
			return __( 'This order already has a payment in progress for a different total. Pay it from your order page, or wait a few minutes for it to expire and place the order again.', 'cobro-inmediato' );
		}
		if ( 'charge_in_progress' === $error->error_code ) {
			return __( 'Your payment is being prepared. Please try again in a few seconds.', 'cobro-inmediato' );
		}
		if ( $error->is_temporary() ) {
			return __( 'We could not reach the payment service. Please try again in a moment.', 'cobro-inmediato' );
		}
		return $this->unavailable();
	}

	/**
	 * The message for a method that cannot be used right now, whatever the reason.
	 */
	private function unavailable(): string {
		return __( 'This payment method is not available right now. Please choose another one or try again later.', 'cobro-inmediato' );
	}

	/**
	 * Where the store is connected, for the settings page.
	 */
	private function connection_summary(): string {
		$connection = Connection::current();
		$page       = esc_url( Admin\ConnectionPage::url() );
		if ( null === $connection ) {
			return esc_html__( 'This store is not connected to a backend yet, so the payment method is not offered at checkout.', 'cobro-inmediato' )
				. sprintf( ' <a href="%1$s">%2$s</a>', $page, esc_html__( 'Connect this store', 'cobro-inmediato' ) );
		}
		return sprintf(
			/* translators: 1: the address of the backend, 2: the id of the store, 3: the webhook URL. */
			esc_html__( 'Connected to %1$s as store %2$s. Webhook URL to keep in the Pey portal: %3$s', 'cobro-inmediato' ),
			'<code>' . esc_html( $connection->backend_url ) . '</code>',
			'<code>' . esc_html( $connection->store_id ) . '</code>',
			'<code>' . esc_html( $connection->pey_webhook_url() ) . '</code>'
		) . sprintf( ' <a href="%1$s">%2$s</a>', $page, esc_html__( 'Manage the connection', 'cobro-inmediato' ) );
	}
}
