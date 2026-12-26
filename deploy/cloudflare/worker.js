// Cloudflare Worker in front of two ResumeAI backends: PRIMARY first, STANDBY when PRIMARY is down.
// Every 10 minutes it also calls all three hosts, so the free ones don't fall asleep.
// Variables: PRIMARY, STANDBY, MODELS (https origins, no trailing slash). Secret: ORIGIN_KEY (checked by Caddy).
const HEALTH_TTL_MS = 15_000;
const health = new Map(); // per Worker instance; each one finds out for itself

async function isUp(origin) {
  const seen = health.get(origin);
  if (seen && seen.until > Date.now()) return seen.up;
  let up = false;
  try {
    up = (await fetch(`${origin}/health`, { signal: AbortSignal.timeout(4000) })).ok;
  } catch {}
  health.set(origin, { up, until: Date.now() + HEALTH_TTL_MS });
  return up;
}

function send(request, origin, env) {
  const url = new URL(request.url);
  const headers = new Headers(request.headers);
  // Always overwritten, so a visitor can't choose their own address
  headers.set("X-Client-IP", request.headers.get("CF-Connecting-IP") || "");
  // Only the primary gets the key: the standby's host has no use for it
  headers.delete("X-Origin-Key");
  if (origin === env.PRIMARY) headers.set("X-Origin-Key", env.ORIGIN_KEY);
  return fetch(origin + url.pathname + url.search, {
    method: request.method, headers, body: request.body, redirect: "manual",
    ...(request.body ? { duplex: "half" } : {}),
  });
}

// "The host is not answering", as opposed to an answer from the app (which uses 500 and 503 itself)
const hostDown = (status) => status === 502 || status === 504 || (status >= 520 && status <= 530);

export default {
  async scheduled(_event, env) {
    await Promise.allSettled([env.PRIMARY, env.STANDBY, env.MODELS].filter(Boolean)
      .map((origin) => fetch(`${origin}/health`, { signal: AbortSignal.timeout(90_000) })));
  },
  async fetch(request, env) {
    const first = (await isUp(env.PRIMARY)) || !(await isUp(env.STANDBY)) ? env.PRIMARY : env.STANDBY;
    // A write may have been done even when no answer came back, so only reads are tried twice
    const canRetry = first === env.PRIMARY && ["GET", "HEAD", "OPTIONS"].includes(request.method);
    let answer;
    try {
      answer = await send(request, first, env);
    } catch {}
    if (!answer || hostDown(answer.status)) {
      health.set(first, { up: false, until: Date.now() + HEALTH_TTL_MS });
      if (canRetry) {
        try {
          answer = await send(request, env.STANDBY, env);
        } catch {}
      }
    }
    return answer || new Response("Backend unavailable", { status: 502 });
  },
};
