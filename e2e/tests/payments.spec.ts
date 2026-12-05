/**
 * A buyer pays an order with CoDi.
 *
 * Every test goes through the store's real checkout in a browser and stops at the order's
 * payment page. The payment itself is simulated at the fake Pey; from there on nothing is
 * helped along: Pey's webhook is verified by the backend, the backend asks Pey, notifies
 * the store, and the store asks the backend before it touches the order.
 */
import { expect, test } from '@playwright/test';

import { subjectsSentTo } from '../support/mail';
import { pay } from '../support/pey';
import { connectStore, storeIsConnected } from '../support/stack';
import { orderOnRecord, paymentApp, paymentTexts, placeOrder, stockOf } from '../support/store';

const ORDER_RECEIVED = /\/order-received\/\d+\//;

test.beforeAll(() => {
	if (!storeIsConnected()) {
		connectStore();
	}
});

test('a buyer pays with the QR and the order is paid on its own', async ({ page }) => {
	const stock = stockOf('demo-50');
	const order = await placeOrder(page, 'demo-50');

	const app = paymentApp(page);
	await expect(app.locator('svg.cobro-inmediato-payment__qr')).toBeVisible();
	await expect(app.locator('.cobro-inmediato-payment__clock')).toContainText(/[0-5]:[0-5]\d/);
	expect(orderOnRecord(order.id)).toMatchObject({ status: 'pending', paid: false, total: '50.00' });

	const payment = await pay(order.id);
	expect(payment).toMatchObject({ method: 'qr', amount: '50.00', webhooks: [200] });

	// Nobody clicks anything: the page learns of the payment and moves on.
	await page.waitForURL(ORDER_RECEIVED, { timeout: 45_000 });
	expect(orderOnRecord(order.id)).toMatchObject({
		status: 'processing',
		paid: true,
		transaction_id: payment.transaction_id,
	});
	expect(stockOf('demo-50')).toBe(stock - 1);
});

test('the same webhook delivered twice changes the order once', async ({ page }) => {
	const stock = stockOf('demo-50');
	const order = await placeOrder(page, 'demo-50');
	await expect(paymentApp(page).locator('svg.cobro-inmediato-payment__qr')).toBeVisible();

	const payment = await pay(order.id, { webhooks: 2 });
	// Pey is told "received" both times; it has no reason to send a third.
	expect(payment.webhooks).toEqual([200, 200]);

	await page.waitForURL(ORDER_RECEIVED, { timeout: 45_000 });
	await expect.poll(() => subjectsSentTo(order.email), { timeout: 30_000 }).toHaveLength(1);
	const paid = orderOnRecord(order.id);
	expect(paid).toMatchObject({ status: 'processing', paid: true, transaction_id: payment.transaction_id });

	// Time enough for a second change to show, had the repeated webhook caused one.
	await page.waitForTimeout(6_000);
	expect(orderOnRecord(order.id)).toEqual(paid);
	expect(paid.notes.filter((note) => note.includes('Cobro Inmediato'))).toHaveLength(1);
	expect(stockOf('demo-50')).toBe(stock - 1);
	expect(await subjectsSentTo(order.email)).toHaveLength(1);
});

test('a second payment of the same QR is noted and changes nothing else', async ({ page }) => {
	const order = await placeOrder(page, 'demo-1');
	await expect(paymentApp(page).locator('svg.cobro-inmediato-payment__qr')).toBeVisible();
	const first = await pay(order.id);
	await page.waitForURL(ORDER_RECEIVED, { timeout: 45_000 });
	const paid = orderOnRecord(order.id);

	// Pey lets a QR be paid again until it expires, and cannot refund it.
	const second = await pay(order.id);
	expect(second.charge_status).toBe('paid');
	expect(second.transaction_id).not.toBe(first.transaction_id);

	await expect
		.poll(() => orderOnRecord(order.id).notes.length, { timeout: 30_000 })
		.toBe(paid.notes.length + 1);
	const noted = orderOnRecord(order.id);
	expect(noted).toMatchObject({ status: 'processing', transaction_id: first.transaction_id });
	expect(noted.notes.at(-1)).toContain('Cobro Inmediato');
});

test('a buyer pays from the request sent to their phone', async ({ page }) => {
	const order = await placeOrder(page, 'demo-50');
	const app = paymentApp(page);
	await expect(app.locator('svg.cobro-inmediato-payment__qr')).toBeVisible();
	const texts = await paymentTexts(page);

	await app.getByRole('button', { name: texts.methodPush, exact: true }).click();
	await app.locator('#cobro-inmediato-phone').fill('55 8765 4321');
	await app.locator('.cobro-inmediato-payment__send').click();
	// The page shows the last four digits and nothing else of the number.
	await expect(app.locator('.cobro-inmediato-payment__panel')).toContainText('4321');
	await expect(app).not.toContainText('8765');

	const payment = await pay(order.id);
	expect(payment.method).toBe('push');

	await page.waitForURL(ORDER_RECEIVED, { timeout: 45_000 });
	expect(orderOnRecord(order.id)).toMatchObject({ status: 'processing', transaction_id: payment.transaction_id });
});

test('a payment of another amount holds the order and tells the buyer', async ({ page }) => {
	const order = await placeOrder(page, 'demo-50');
	const app = paymentApp(page);
	await expect(app.locator('svg.cobro-inmediato-payment__qr')).toBeVisible();

	const payment = await pay(order.id, { amount: '49.00' });
	expect(payment).toMatchObject({ amount: '49.00', charge_amount: '50.00' });

	await expect(app.locator('.cobro-inmediato-payment__panel--amount_mismatch')).toBeVisible({ timeout: 45_000 });
	expect(page.url()).not.toMatch(ORDER_RECEIVED);
	expect(orderOnRecord(order.id)).toMatchObject({ status: 'on-hold', paid: false });
});

test('a payment whose webhook never arrives is still found', async ({ page }) => {
	test.setTimeout(240_000);
	const order = await placeOrder(page, 'demo-1');
	await expect(paymentApp(page).locator('svg.cobro-inmediato-payment__qr')).toBeVisible();

	const payment = await pay(order.id, { webhooks: 0 });
	expect(payment.webhooks).toEqual([]);

	// The backend asks Pey about every open charge once a minute.
	await page.waitForURL(ORDER_RECEIVED, { timeout: 150_000 });
	expect(orderOnRecord(order.id)).toMatchObject({ status: 'processing', transaction_id: payment.transaction_id });
});

test('a charge nobody pays runs out, and the buyer starts over @slow', async ({ page }) => {
	test.setTimeout(14 * 60_000);
	const order = await placeOrder(page, 'demo-1');
	const app = paymentApp(page);
	await expect(app.locator('svg.cobro-inmediato-payment__qr')).toBeVisible();

	// Six minutes of the QR, the backend's patience after them, and its next look.
	const expired = app.locator('.cobro-inmediato-payment__panel--expired');
	await expect(expired).toBeVisible({ timeout: 11 * 60_000 });
	await expect(app.locator('svg.cobro-inmediato-payment__qr')).toHaveCount(0);
	expect(orderOnRecord(order.id)).toMatchObject({ status: 'cancelled', paid: false });
	// Neither Pey nor the order can be revived: the only way on is a new order.
	await expect(pay(order.id)).rejects.toThrow(/expired/);
	await expired.locator('a.button').click();
	await page.waitForURL(/\/checkout\/?$/);
});
