/**
 * Who may change things: from the public address, visitors read and the administrator changes (backend app/access.py).
 * A visitor sees a sign-in link after the menus; a refused action says why, with the same link.
 */
import { notify } from './Notify.js';

const SIGN_IN = 'sign-in';      // relative: works behind the /noted/ prefix
const QUIET_MS = 8000;          // one notice for a burst of refused events (a click on a cell sends several)
let _last = 0;

export function signInNeeded() {
    const now = Date.now();
    if (now - _last < QUIET_MS) return;
    _last = now;
    notify.open({
        type: 'warning', duration: 7000,
        message: `Only the administrator can change things here. <a href="${SIGN_IN}" style="color:inherit;text-decoration:underline">Sign in</a>`,
    });
}

export async function initAccess(client) {
    const plainFetch = window.fetch.bind(window);
    window.fetch = async (...args) => {
        const response = await plainFetch(...args);
        if (response.status === 403 && response.headers.get('X-Noted-Sign-In')) signInNeeded();
        return response;
    };
    client.on('access:denied', signInNeeded);

    const answer = await plainFetch('api/access');
    if (!answer.ok || (await answer.json()).can_change) return;
    const link = document.createElement('a');
    link.className = 'sign-in-link';
    link.href = SIGN_IN;
    link.textContent = 'Sign in to make changes';
    link.title = 'You can read everything; changing it needs the administrator’s sign-in';
    document.getElementById('menubar').appendChild(link);
}
