/**
 * Browser tests of the local store (`make up`), with the backend on the fake Pey.
 *
 * One worker, one file after the other: the tests share one store, and the connection test
 * disconnects it for a moment. A test tagged @slow waits for a charge to run out (about
 * seven minutes) and runs only with E2E_SLOW=1 (`make e2e SLOW=1`).
 */
import { defineConfig, devices } from '@playwright/test';

import { STORE_URL } from './support/stack';

export default defineConfig({
	testDir: './tests',
	outputDir: './test-results',
	fullyParallel: false,
	workers: 1,
	forbidOnly: Boolean(process.env.CI),
	// A payment that only works at the second attempt is a finding, not noise.
	retries: 0,
	timeout: 120_000,
	expect: { timeout: 20_000 },
	reporter: process.env.CI ? [['list'], ['github'], ['html', { open: 'never' }]] : [['list']],
	grepInvert: process.env.E2E_SLOW ? undefined : /@slow/,
	globalSetup: './support/global-setup.ts',
	globalTeardown: './support/global-teardown.ts',
	use: {
		baseURL: STORE_URL,
		locale: 'es-MX',
		timezoneId: 'America/Mexico_City',
		trace: 'retain-on-failure',
		screenshot: 'only-on-failure',
	},
	projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
});
