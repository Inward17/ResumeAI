/**
 * Authenticated fetch wrapper.
 *
 * Every backend route requires an OAuth 2.0 bearer token. We send the
 * signed-in user's Firebase ID token (Google OAuth / email sign-in); the
 * Firebase SDK refreshes it automatically before it expires.
 */
import { signOut } from 'firebase/auth';
import { auth } from '../firebase';

export const API_BASE_URL = import.meta.env.VITE_API_URL || 'http://localhost:8000';

// How long to wait for the server to start answering. Loads allow for a sleeping free-tier
// server waking up; changes and AI work take longer; uploads depend on the user's connection.
const LOAD_TIMEOUT_MS = 60_000;
const CHANGE_TIMEOUT_MS = 150_000;
const UPLOAD_TIMEOUT_MS = 600_000;

const defaultTimeout = ({ method = 'GET', body }) => {
    if (body instanceof FormData) return UPLOAD_TIMEOUT_MS;
    return method === 'GET' ? LOAD_TIMEOUT_MS : CHANGE_TIMEOUT_MS;
};

/** `timeout` (ms) replaces the default wait; network failures reject with a message fit to show */
export const apiFetch = async (path, { timeout, ...options } = {}) => {
    const controller = new AbortController();
    const abort = () => controller.abort();
    if (options.signal?.aborted) abort();
    options.signal?.addEventListener('abort', abort, { once: true });
    let timedOut = false;
    const timer = setTimeout(() => { timedOut = true; abort(); }, timeout ?? defaultTimeout(options));

    let response;
    try {
        const user = auth?.currentUser;
        const token = user ? await user.getIdToken() : null;

        const headers = new Headers(options.headers || {});
        if (token) headers.set('Authorization', `Bearer ${token}`);

        response = await fetch(`${API_BASE_URL}${path}`, { ...options, headers, signal: controller.signal });
    } catch (err) {
        if (timedOut) {
            throw new Error((options.method || 'GET') === 'GET'
                ? 'The server took too long to answer. Try again in a moment.'
                : 'The server took too long to answer. Check whether your change was saved before trying again.', { cause: err });
        }
        // fetch says only "Failed to fetch" (the wording differs per browser)
        if (err instanceof TypeError || err?.code === 'auth/network-request-failed') {
            throw new Error("Couldn't reach the server. Check your connection and try again.", { cause: err });
        }
        throw err; // the caller cancelled, or the sign-in is no longer valid
    } finally {
        clearTimeout(timer);
    }

    if (response.status === 401 && auth) {
        // Token revoked/invalid — end the session; ProtectedRoute redirects to /login
        await signOut(auth).catch(() => {});
    }
    return response;
};

/**
 * Readable text from a FastAPI error `detail`: a string for HTTPException,
 * or an array of {loc, msg} for request validation errors (422).
 * Returns '' when there is nothing usable, so callers can fall back.
 */
export const errorDetail = (detail) => {
    if (typeof detail === 'string') return detail;
    if (!Array.isArray(detail)) return '';
    return detail.map((d) => {
        const field = (d?.loc || []).filter((p) => typeof p === 'string' && p !== 'body').pop();
        const msg = d?.msg || 'Invalid value';
        return field ? `${field.replace(/_/g, ' ')}: ${msg}` : msg;
    }).join('; ');
};
