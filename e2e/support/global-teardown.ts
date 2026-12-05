/** After the last test: the administrator made for the run goes away with its session. */
import { removeAdmin } from './admin';

export default function globalTeardown(): void {
	removeAdmin();
}
