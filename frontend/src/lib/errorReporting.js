/**
 * Browser error reporting: uncaught errors, unhandled promise rejections and React
 * render errors go to POST /api/client-errors, where they become a log line, a span
 * event and a metric (docs/OBSERVABILITY.md). No SDK, no cookies, no auth header.
 *
 * Privacy: only the page path is sent (no query string or hash), invite and
 * scheduling tokens in the path are replaced, and query strings are cut from
 * messages and stacks. The backend scrubs again.
 */
import { API_BASE_URL } from '../services/api';

const MAX_REPORTS_PER_PAGE = 10;
const sent = new Set();

const stripQueries = (text) => (text || '').replace(/\?[^\s)'"]*/g, '');

export const pagePath = (path = window.location.pathname) =>
  path.replace(/\/(schedule|join)\/[^/]+/g, '/$1/:token');

export function reportError(kind, error, componentStack) {
  try {
    const message = stripQueries(String(error?.message || error || 'Unknown error')).slice(0, 500);
    const key = `${kind}:${message}`;
    if (sent.has(key) || sent.size >= MAX_REPORTS_PER_PAGE) return;
    sent.add(key);
    fetch(`${API_BASE_URL}/api/client-errors`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      keepalive: true,
      body: JSON.stringify({
        kind,
        message,
        error_type: String(error?.name || '').slice(0, 100) || null,
        stack: stripQueries(error?.stack).slice(0, 4000) || null,
        component_stack: stripQueries(componentStack).slice(0, 2000) || null,
        path: pagePath().slice(0, 300),
      }),
    }).catch(() => {});
  } catch {
    // Reporting must never throw
  }
}

export function installGlobalErrorHandlers() {
  window.addEventListener('error', (event) => reportError('error', event.error || event.message));
  window.addEventListener('unhandledrejection', (event) => reportError('unhandledrejection', event.reason));
}
