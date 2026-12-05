/**
 * The administrator the tests sign in as: made for one run and removed after it, so that
 * nothing here needs, reads or changes the password of the store's own administrator.
 */
import { randomBytes } from 'node:crypto';
import { mkdirSync, rmSync } from 'node:fs';
import path from 'node:path';

import { chromium } from '@playwright/test';

import { php, STORE_URL } from './stack';

const LOGIN = 'e2e-admin';

/** Where the signed-in session is kept between the tests of one run (gitignored). */
export const ADMIN_SESSION = path.resolve(__dirname, '..', '.auth', 'admin.json');

export function removeAdmin(): void {
	php<boolean>(`
		require_once ABSPATH . 'wp-admin/includes/user.php';
		$user = get_user_by( 'login', '${LOGIN}' );
		if ( $user ) {
			wp_delete_user( $user->ID );
		}
		echo 'true';
	`);
	rmSync(path.dirname(ADMIN_SESSION), { recursive: true, force: true });
}

/** Creates the administrator and signs in once; the tests reuse that session. */
export async function signInAsNewAdmin(): Promise<void> {
	removeAdmin();
	// Only letters, digits, "-" and "_": safe inside the quotes of the PHP below.
	const password = randomBytes(24).toString('base64url');
	php<number>(`
		echo wp_json_encode(
			wp_insert_user(
				array(
					'user_login' => '${LOGIN}',
					'user_pass'  => '${password}',
					'user_email' => '${LOGIN}@example.com',
					'role'       => 'administrator',
				)
			)
		);
	`);

	mkdirSync(path.dirname(ADMIN_SESSION), { recursive: true });
	const browser = await chromium.launch();
	try {
		const page = await browser.newPage({ baseURL: STORE_URL });
		await page.goto('/wp-login.php');
		await page.locator('#user_login').fill(LOGIN);
		await page.locator('#user_pass').fill(password);
		await page.locator('#wp-submit').click();
		await page.waitForURL(/\/wp-admin\//);
		await page.context().storageState({ path: ADMIN_SESSION });
	} finally {
		await browser.close();
	}
}
