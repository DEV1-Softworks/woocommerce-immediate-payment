/**
 * The store, from both sides of the counter: a buyer who goes through the checkout in a
 * browser, and what WooCommerce has on record about the order afterwards.
 */
import { randomBytes } from 'node:crypto';

import { expect, type Locator, type Page } from '@playwright/test';

import { php } from './stack';

export type Sku = 'demo-1' | 'demo-50' | 'demo-500';

export interface PlacedOrder {
	id: number;
	/** The buyer's address, unique to the order, to find its emails by. */
	email: string;
}

export interface OrderOnRecord {
	status: string;
	total: string;
	transaction_id: string;
	paid: boolean;
	/** The order's notes, oldest first, in the store's language. */
	notes: string[];
}

interface StoreFacts {
	checkout: string;
	products: Record<Sku, string>;
}

let facts: StoreFacts | undefined;

function store(): StoreFacts {
	facts ??= php<StoreFacts>(`
		$products = array();
		foreach ( array( 'demo-1', 'demo-50', 'demo-500' ) as $sku ) {
			$products[ $sku ] = get_permalink( wc_get_product_id_by_sku( $sku ) );
		}
		echo wp_json_encode( array( 'checkout' => wc_get_checkout_url(), 'products' => $products ) );
	`);
	return facts;
}

/** What WooCommerce says about an order right now. */
export function orderOnRecord(id: number): OrderOnRecord {
	return php<OrderOnRecord>(`
		$order = wc_get_order( ${Number(id)} );
		$notes = array_reverse( wc_get_order_notes( array( 'order_id' => $order->get_id() ) ) );
		echo wp_json_encode(
			array(
				'status'         => $order->get_status(),
				'total'          => $order->get_total(),
				'transaction_id' => $order->get_transaction_id(),
				'paid'           => null !== $order->get_date_paid(),
				'notes'          => array_values( array_map( static fn( $note ) => wp_strip_all_tags( $note->content ), $notes ) ),
			)
		);
	`);
}

export function stockOf(sku: Sku): number {
	return php<number>(`echo wp_json_encode( wc_get_product( wc_get_product_id_by_sku( '${sku}' ) )->get_stock_quantity() );`);
}

/** Puts the sample products back at 100 in stock, so that no run finds them sold out. */
export function restock(): void {
	php<boolean>(`
		foreach ( array( 'demo-1', 'demo-50', 'demo-500' ) as $sku ) {
			wc_update_product_stock( wc_get_product( wc_get_product_id_by_sku( $sku ) ), 100 );
		}
		echo 'true';
	`);
}

/**
 * Buys one product as a guest, choosing CoDi at the checkout, and stops where the store
 * sends the buyer next: the order's payment page.
 */
export async function placeOrder(page: Page, sku: Sku): Promise<PlacedOrder> {
	const email = `e2e+${randomBytes(6).toString('hex')}@example.com`;

	await page.goto(store().products[sku]);
	await page.locator('button.single_add_to_cart_button').click();
	await expect(page.locator('.wc-block-mini-cart__badge, .wc-block-mini-cart__quantity-badge').first()).toContainText('1');

	await page.goto(store().checkout);
	await page.locator('#email').fill(email);
	await page.locator('#billing-first_name').fill('Ana');
	await page.locator('#billing-last_name').fill('Prueba');
	await page.locator('#billing-address_1').fill('Av. Paseo de la Reforma 222');
	await page.locator('#billing-city').fill('Ciudad de México');
	await page.locator('#billing-postcode').fill('06600');
	await page.locator('#billing-phone').fill('55 1234 5678');

	// With one payment method WooCommerce shows it without a choice; with more, as a radio.
	const choice = page.locator('input[name="radio-control-wc-payment-method-options"][value="cobro_inmediato"]');
	if ((await choice.count()) > 0) {
		await choice.check();
	}
	await expect(page.locator('.wc-block-checkout__payment-method')).toContainText('CoDi');

	await page.locator('.wc-block-components-checkout-place-order-button').click();
	await page.waitForURL(/\/order-pay\/\d+\//, { timeout: 60_000 });
	const id = Number(/\/order-pay\/(\d+)\//.exec(page.url())?.[1]);
	expect(id).toBeGreaterThan(0);
	return { id, email };
}

/** The payment page's own frame, where its script draws. */
export function paymentApp(page: Page): Locator {
	return page.locator('#cobro-inmediato-payment-app');
}

/** The texts of the payment page in the store's language, as the page itself got them. */
export async function paymentTexts(page: Page): Promise<Record<string, string>> {
	const config = await paymentApp(page).getAttribute('data-config');
	return (JSON.parse(config ?? '{}') as { i18n?: Record<string, string> }).i18n ?? {};
}
