<?php
/**
 * Values the tests share.
 *
 * @package CobroInmediato
 */

declare( strict_types=1 );

// phpcs:disable Squiz.Commenting, Generic.Commenting

const COBRO_INMEDIATO_TEST_STORE_ID = 'st_0123456789abcdef01234567';
// Made up, like every secret in these tests.
const COBRO_INMEDIATO_TEST_STORE_SECRET  = 'whsec_c3RvcmUtcmVxdWVzdC10ZXN0LXZlY3Rvci1rZXktMDE='; // gitleaks:allow
const COBRO_INMEDIATO_TEST_NOTIFY_SECRET = 'whsec_bm90aWZ5LXNlY3JldC1mb3ItdW5pdC10ZXN0cy0wMQ=='; // gitleaks:allow
const COBRO_INMEDIATO_TEST_CHARGE_ID     = 'ch_2f1c9a7e5b3d4c6f8a0b1c2d3e4f5a6b';

/**
 * A charge as the backend answers it, for the order the fake WC_Order is by default.
 *
 * @param array<string, mixed> $changes Fields to replace or add; null removes one.
 * @return array<string, mixed>
 */
function cobro_inmediato_test_charge( array $changes = array() ): array {
	$charge = array(
		'charge_id'      => COBRO_INMEDIATO_TEST_CHARGE_ID,
		'order_id'       => '1001',
		'order_key_hash' => hash( 'sha256', 'wc_order_abcDEF123' ),
		'status'         => 'pending',
		'amount'         => '150.00',
		'expires_at'     => '2026-12-04T18:06:00+00:00',
		'method'         => 'qr',
		'qr_string'      => '{"TYP":20,"v":{"DEV":"..."}}',
	);
	foreach ( $changes as $name => $value ) {
		if ( null === $value ) {
			unset( $charge[ $name ] );
		} else {
			$charge[ $name ] = $value;
		}
	}
	return $charge;
}
