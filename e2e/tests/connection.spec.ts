/**
 * A merchant connects the store from its admin pages, and looks at an order.
 *
 * Runs before the payment tests (files run in alphabetical order): it disconnects the
 * store and connects it again through the wizard, so the payments after it also prove
 * that a connection made by hand in a browser works.
 */
import { randomBytes } from 'node:crypto';

import { expect, test } from '@playwright/test';

import { ADMIN_SESSION } from '../support/admin';
import { pay } from '../support/pey';
import {
	backend,
	BACKEND_URL_FOR_THE_STORE,
	connectStore,
	php,
	STORE_URL_FOR_THE_BACKEND,
	storeIsConnected,
	wp,
} from '../support/stack';
import { placeOrder } from '../support/store';

const CONNECTION_PAGE = '/wp-admin/admin.php?page=cobro-inmediato';

test.use({ storageState: ADMIN_SESSION });

test.afterAll(() => {
	// Whatever happened above, the tests that follow need a connected store.
	if (!storeIsConnected()) {
		connectStore();
	}
});

test('the wizard connects the store and WordPress keeps no Pey credential', async ({ page }) => {
	await page.goto(CONNECTION_PAGE);
	await expect(page.locator('.cobro-inmediato-status.is-ok')).toBeVisible();
	const storeId = (await page.locator('code').filter({ hasText: /^st_[0-9a-f]{24}$/ }).first().innerText()).trim();

	// Disconnecting asks first, and "no" means no.
	const disconnect = page.locator('form[data-cobro-confirm] button[type="submit"]');
	page.once('dialog', (dialog) => void dialog.dismiss());
	await disconnect.click();
	await expect(page.locator('.cobro-inmediato-status.is-ok')).toBeVisible();
	expect(storeIsConnected()).toBe(true);

	page.once('dialog', (dialog) => void dialog.accept());
	await disconnect.click();
	const wizard = page.locator('form.cobro-inmediato-connect');
	await expect(wizard).toBeVisible();
	expect(storeIsConnected()).toBe(false);

	// The operator issues a code for this store; it is shown once.
	const issued = backend('scripts/issue_onboarding_code.py', '--store-id', storeId);
	const code = /^Onboarding code:\s+(\S+)$/m.exec(issued)?.[1] ?? '';
	expect(code.startsWith(`${storeId}.`)).toBe(true);
	const apiKey = `e2e-key-${randomBytes(12).toString('hex')}`;
	const webhookSecret = `whsec_${randomBytes(24).toString('base64')}`;

	// The webhook URL is worked out in the page, before anything is sent anywhere.
	const webhookUrl = wizard.locator('.cobro-inmediato-webhook-url');
	const copy = wizard.locator('[data-cobro-webhook] [data-cobro-copy]');
	await expect(copy).toBeDisabled();
	await wizard.locator('input[name="backend_url"]').fill(BACKEND_URL_FOR_THE_STORE);
	await wizard.locator('input[name="onboarding_code"]').fill(code);
	await expect(webhookUrl).toHaveText(`${BACKEND_URL_FOR_THE_STORE}/v1/pey/webhooks/${storeId}`);
	await expect(copy).toBeEnabled();

	// A code that is not the one issued connects nothing, and no secret is printed back.
	const wrongCode = `${storeId}.${randomBytes(32).toString('base64url').slice(0, 43)}`;
	await wizard.locator('input[name="onboarding_code"]').fill(wrongCode);
	await wizard.locator('input[name="pey_api_key"]').fill(apiKey);
	await wizard.locator('input[name="pey_webhook_secret"]').fill(webhookSecret);
	await wizard.locator('details summary').click();
	await wizard.locator('input[name="site_url"]').fill(STORE_URL_FOR_THE_BACKEND);
	await wizard.locator('button[type="submit"]').click();
	await expect(page.locator('.notice-error')).toBeVisible();
	await expect(wizard.locator('input[name="backend_url"]')).toHaveValue(BACKEND_URL_FOR_THE_STORE);
	await expect(wizard.locator('input[name="pey_api_key"]')).toHaveValue('');
	await expect(wizard.locator('input[name="pey_webhook_secret"]')).toHaveValue('');
	await expect(wizard.locator('input[name="onboarding_code"]')).toHaveValue('');
	expect(await page.content()).not.toContain(apiKey);
	expect(storeIsConnected()).toBe(false);

	// The real code, with both credentials, in one request.
	await wizard.locator('input[name="onboarding_code"]').fill(code);
	await wizard.locator('input[name="pey_api_key"]').fill(apiKey);
	await wizard.locator('input[name="pey_webhook_secret"]').fill(webhookSecret);
	await wizard.locator('button[type="submit"]').click();
	await expect(page.locator('.notice-success')).toBeVisible();
	await expect(page.locator('.cobro-inmediato-status.is-ok')).toBeVisible();
	await expect(page.locator('#cobro-inmediato-webhook-url')).toHaveText(
		`${BACKEND_URL_FOR_THE_STORE}/v1/pey/webhooks/${storeId}`,
	);
	expect(storeIsConnected()).toBe(true);

	// Neither Pey credential is in the page, and neither is anywhere in WordPress's database.
	const shown = await page.content();
	for (const secret of [apiKey, webhookSecret, code.split('.')[1] ?? code]) {
		expect(shown).not.toContain(secret);
	}
	// The search prints what it finds: the store's id is found, the credentials are not.
	expect(wp('db', 'search', storeId, '--all-tables')).toContain(storeId);
	expect(wp('db', 'search', apiKey, '--all-tables')).toBe('');
	expect(wp('db', 'search', webhookSecret.slice(6), '--all-tables')).toBe('');
});

test('a connected store replaces its webhook secret, and has nowhere to enter a Pey API key without a code', async ({ page }) => {
	await page.goto(CONNECTION_PAGE);
	await expect(page.locator('.cobro-inmediato-status.is-ok')).toBeVisible();

	// The one field for a key is in the form that also takes an onboarding code.
	await expect(page.locator('input[name="pey_api_key"]')).toHaveCount(1);
	await expect(
		page.locator('form.cobro-inmediato-connect:has(input[name="onboarding_code"]) input[name="pey_api_key"]'),
	).toHaveCount(1);

	const form = page.locator('form:has(input[name="action"][value="cobro_inmediato_pey_webhook_secret"])');
	await expect(form.locator('input:not([type="hidden"])')).toHaveCount(1);
	const webhookSecret = `whsec_${randomBytes(24).toString('base64')}`;
	await form.locator('input[name="pey_webhook_secret"]').fill(webhookSecret);
	await form.locator('button[type="submit"]').click();
	await expect(page.locator('.notice-success')).toBeVisible();
	await expect(page.locator('.cobro-inmediato-status.is-ok')).toBeVisible();

	// The new secret went to the backend and stayed nowhere here. The payments of the
	// tests that follow are announced by webhooks signed with it.
	expect(await page.content()).not.toContain(webhookSecret);
	expect(wp('db', 'search', webhookSecret.slice(6), '--all-tables')).toBe('');
});

test('a visitor who is not signed in gets nowhere near the connection', async ({ browser }) => {
	const context = await browser.newContext({ storageState: undefined });
	const page = await context.newPage();

	await page.goto(CONNECTION_PAGE);
	await expect(page).toHaveURL(/wp-login\.php/);
	const answer = await context.request.post('/wp-admin/admin-post.php', {
		form: { action: 'cobro_inmediato_disconnect' },
		maxRedirects: 0,
		failOnStatusCode: false,
	});
	expect(answer.status()).toBeGreaterThanOrEqual(300);
	expect(storeIsConnected()).toBe(true);
	await context.close();
});

test('the order shows its charge to the merchant, who can ask the backend again', async ({ page, browser }) => {
	const buyer = await browser.newContext({ storageState: undefined, locale: 'es-MX' });
	const order = await placeOrder(await buyer.newPage(), 'demo-1');
	const pageOfTheOrder = php<string>(`echo wp_json_encode( wc_get_order( ${order.id} )->get_edit_order_url() );`);

	await page.goto(pageOfTheOrder);
	const box = page.locator('#cobro-inmediato-charge');
	await expect(box).toBeVisible();
	const awaiting = await box.locator('strong').first().innerText();

	// "Check now" is an action with a nonce: it comes back to the order with what it found.
	await box.locator('a.button').click();
	await expect(box.locator('.notice')).toBeVisible();
	await expect(box.locator('strong').first()).toHaveText(awaiting);

	const payment = await pay(order.id);
	await expect
		.poll(async () => {
			await page.goto(pageOfTheOrder);
			return box.innerText();
		}, { timeout: 45_000 })
		.toContain(payment.transaction_id);
	// A paid order has nothing left to check.
	await expect(box.locator('a.button')).toHaveCount(0);
	await expect(page.locator('#order_status')).toHaveValue('wc-processing');
	await buyer.close();
});
