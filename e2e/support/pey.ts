/**
 * The buyer's bank and Pey, played by the local backend's simulator (`/_fake-pey`): it pays
 * the instrument the buyer is looking at and delivers the webhook Pey would send. What the
 * backend and the store make of that is theirs to do, and what the tests look at.
 */
import { BACKEND_URL } from './stack';

export interface SimulatedPayment {
	order_id: string;
	store_id: string;
	charge_id: string;
	charge_status: string;
	method: 'qr' | 'push' | 'link';
	amount: string;
	charge_amount: string;
	transaction_id: string;
	webhook_id: string;
	/** The status the backend answered to each delivery of the webhook. */
	webhooks: number[];
}

export interface PaymentOptions {
	/** Pay this instead of the amount of the charge (a QR only). */
	amount?: string;
	/** Times the webhook is delivered, with one id. 0 for a webhook that never arrives. */
	webhooks?: number;
}

/** Which Pey the local backend talks to: `fake`, or `null` when the simulator is not there. */
export async function peyMode(): Promise<string | null> {
	const answer = await fetch(`${BACKEND_URL}/_fake-pey`);
	if (!answer.ok) {
		return null;
	}
	return ((await answer.json()) as { pey_mode?: string }).pey_mode ?? null;
}

export async function pay(orderId: number, options: PaymentOptions = {}): Promise<SimulatedPayment> {
	const answer = await fetch(`${BACKEND_URL}/_fake-pey/payments`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ order_id: String(orderId), ...options }),
	});
	if (!answer.ok) {
		throw new Error(`The payment of order ${orderId} was not simulated: ${answer.status} ${await answer.text()}`);
	}
	return (await answer.json()) as SimulatedPayment;
}
