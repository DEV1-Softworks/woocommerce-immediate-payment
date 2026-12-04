<?php
/**
 * A WooCommerce order reduced to what the plugin does with one.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

// phpcs:disable WordPress.NamingConventions.PrefixAllGlobals, Squiz.Commenting, Generic.Commenting, PEAR.NamingConventions.ValidClassName

class WC_Order {

	/** @var array<string, mixed> */
	public array $meta = array();

	/** @var list<string> */
	public array $notes = array();

	/** @var list<string> Every change of status, in order. */
	public array $transitions = array();

	public string $transaction_id = '';

	public int $saves = 0;

	public function __construct(
		private int $id = 1001,
		private string $total = '150.00',
		private string $status = 'pending',
		private string $order_key = 'wc_order_abcDEF123' // gitleaks:allow -- a made-up order key.
	) {
	}

	public function get_id(): int {
		return $this->id;
	}

	public function get_order_number(): string {
		return (string) $this->id;
	}

	public function get_order_key(): string {
		return $this->order_key;
	}

	public function get_total(): string {
		return $this->total;
	}

	public function get_status(): string {
		return $this->status;
	}

	/** @param string|list<string> $status */
	public function has_status( string|array $status ): bool {
		return in_array( $this->status, (array) $status, true );
	}

	public function get_meta( string $key ): mixed {
		return $this->meta[ $key ] ?? '';
	}

	public function update_meta_data( string $key, mixed $value ): void {
		$this->meta[ $key ] = $value;
	}

	public function save(): int {
		++$this->saves;
		return $this->id;
	}

	public function add_order_note( string $note ): int {
		$this->notes[] = $note;
		return count( $this->notes );
	}

	public function set_transaction_id( string $transaction_id ): void {
		$this->transaction_id = $transaction_id;
	}

	public function update_status( string $status, string $note = '' ): bool {
		$this->transitions[] = $status;
		$this->status        = $status;
		if ( '' !== $note ) {
			$this->notes[] = $note;
		}
		return true;
	}

	public function payment_complete( string $transaction_id = '' ): bool {
		$this->transaction_id = $transaction_id;
		$this->transitions[]  = 'processing';
		$this->status         = 'processing';
		return true;
	}
}
