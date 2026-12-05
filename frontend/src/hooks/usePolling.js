import { useEffect } from 'react';

/** Next wait: back to the minimum after a change, otherwise 1.5x longer up to the maximum. */
export const nextDelay = (delay, changed, minMs, maxMs) => (changed ? minMs : Math.min(maxMs, Math.round(delay * 1.5)));

/**
 * Polls `poll(signal)` while `enabled`. `poll` resolves to a key describing what it saw:
 * a different key than last time counts as a change (wait resets to minMs), the same key
 * backs off towards maxMs, and `null` stops polling. One request at a time, nothing while
 * the tab is hidden (polls at once when it is shown again), aborted on unmount. Errors
 * wait maxMs and try again. A new `poll` function (or enabled turning on) starts over.
 */
export default function usePolling(poll, { enabled = true, immediate = true, minMs = 3000, maxMs = 10000 } = {}) {
  useEffect(() => {
    if (!enabled) return undefined;
    const ctrl = new AbortController();
    let timer = null;
    let delay = minMs;
    let last;
    let busy = false;
    let stopped = false;

    const schedule = (ms) => {
      clearTimeout(timer);
      if (!stopped && !document.hidden) timer = setTimeout(run, ms);
    };
    async function run() {
      if (busy || stopped) return;
      busy = true;
      try {
        const key = await poll(ctrl.signal);
        if (key === null) stopped = true;
        else {
          delay = nextDelay(delay, key !== last, minMs, maxMs);
          last = key;
        }
      } catch {
        delay = maxMs;
      } finally {
        busy = false;
      }
      if (!ctrl.signal.aborted) schedule(delay);
    }
    const onVisibility = () => {
      if (document.hidden) clearTimeout(timer);
      else { delay = minMs; schedule(0); }
    };

    document.addEventListener('visibilitychange', onVisibility);
    schedule(immediate ? 0 : minMs);
    return () => {
      stopped = true;
      ctrl.abort();
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [poll, enabled, immediate, minMs, maxMs]);
}
