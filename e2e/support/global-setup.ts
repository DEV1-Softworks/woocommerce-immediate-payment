/**
 * Before any test: make sure this is a place where a test may pay.
 *
 * The tests pay orders. They must never run against a backend that talks to the real Pey,
 * so the first thing checked is that the local backend's payment simulator answers, which
 * it only does in fake mode.
 */
import { removeAdmin, signInAsNewAdmin } from './admin';
import { peyMode } from './pey';
import { BACKEND_URL, connectStore, storeIsConnected } from './stack';
import { restock } from './store';

export default async function globalSetup(): Promise<void> {
	let mode: string | null;
	try {
		mode = await peyMode();
	} catch {
		throw new Error(`The local backend does not answer at ${BACKEND_URL}. Start the local store first: make up`);
	}
	if (mode !== 'fake') {
		throw new Error(
			'The local backend talks to the real Pey. The browser tests pay orders and only run against the fake one: make fake-mode',
		);
	}
	if (!storeIsConnected()) {
		connectStore();
	}
	restock();
	removeAdmin();
	await signInAsNewAdmin();
}
