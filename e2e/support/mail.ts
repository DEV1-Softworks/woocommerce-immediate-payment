/** The emails the store sent, which Mailpit caught. */
import { MAILPIT_URL } from './stack';

interface MailpitSearch {
	messages: { Subject: string }[];
}

/** The subjects of every email sent to an address. */
export async function subjectsSentTo(address: string): Promise<string[]> {
	const query = encodeURIComponent(`to:"${address}"`);
	const answer = await fetch(`${MAILPIT_URL}/api/v1/search?query=${query}`);
	if (!answer.ok) {
		throw new Error(`Mailpit answered ${answer.status}`);
	}
	return ((await answer.json()) as MailpitSearch).messages.map((message) => message.Subject);
}
