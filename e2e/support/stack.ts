/**
 * The running local environment: where it listens, and a way into its containers.
 *
 * Commands run with `docker compose exec` in containers that are already up, so nothing
 * here starts or stops anything. PHP and Python are sent on standard input, never as an
 * argument: no quoting to get wrong, and nothing of it shows in a process list.
 */
import { execFileSync } from 'node:child_process';
import path from 'node:path';

export const STORE_URL = process.env.COBRO_STORE_URL ?? 'http://localhost:8080';
export const BACKEND_URL = process.env.COBRO_BACKEND_URL ?? 'http://localhost:8787';
export const MAILPIT_URL = process.env.COBRO_MAILPIT_URL ?? 'http://localhost:8025';

/** How the store's containers reach each other, which is what the store is told. */
export const BACKEND_URL_FOR_THE_STORE = 'http://backend:8787';
export const STORE_URL_FOR_THE_BACKEND = 'http://wordpress';

const COMPOSE_FILE = path.resolve(__dirname, '..', '..', 'docker', 'compose.yml');

function inContainer(service: string, command: string[], input = ''): string {
	return execFileSync(
		'docker',
		['compose', '--progress', 'quiet', '-f', COMPOSE_FILE, 'exec', '-T', service, ...command],
		{ encoding: 'utf8', input, stdio: ['pipe', 'pipe', 'pipe'], timeout: 60_000 },
	).trim();
}

/** WP-CLI in the store. The `cron` service is a WP-CLI container that is always up. */
export function wp(...command: string[]): string {
	return inContainer('cron', ['wp', ...command]);
}

/** Runs PHP inside WordPress and returns what it printed, decoded from JSON. */
export function php<T>(code: string): T {
	return JSON.parse(inContainer('cron', ['wp', 'eval-file', '-'], `<?php ${code}`)) as T;
}

/** Runs one of the backend's own command-line tools, next to the backend. */
export function backend(...command: string[]): string {
	return inContainer('backend', ['python', ...command]);
}

/** Whether the store's plugin is connected to a backend that accepts it. */
export function storeIsConnected(): boolean {
	try {
		wp('cobro-inmediato', 'status');
		return true;
	} catch {
		return false;
	}
}

/** Connects the store the way `make up` does, if a test left it disconnected. */
export function connectStore(): void {
	execFileSync('bash', [path.resolve(__dirname, '..', '..', 'docker', 'connect-store.sh')], {
		encoding: 'utf8',
		stdio: ['ignore', 'pipe', 'pipe'],
		timeout: 120_000,
	});
}
