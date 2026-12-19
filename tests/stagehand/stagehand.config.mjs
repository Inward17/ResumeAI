import 'dotenv/config';
import { localBrowser, Stagehand } from '@browserbasehq/stagehand';

export const BASE_URL = (process.env.BASE_URL || 'http://localhost:3000').replace(/\/$/, '');
export const MODEL_NAME = process.env.STAGEHAND_MODEL || 'google/gemini-3.5-flash-lite';
export const HEADLESS = (process.env.STAGEHAND_HEADLESS || 'true').toLowerCase() !== 'false';
export const SAMPLE_JOB_ID = (process.env.SAMPLE_JOB_ID || '').trim();

const LOCAL_HOSTS = new Set(['localhost', '127.0.0.1', '::1', '[::1]']);

export function assertLocalBaseUrl(rawUrl) {
  let parsed;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new Error(`Invalid BASE_URL "${rawUrl}". Expected an http(s) URL on localhost or 127.0.0.1.`);
  }
  if (!['http:', 'https:'].includes(parsed.protocol)) {
    throw new Error(`Unsupported BASE_URL protocol "${parsed.protocol}". Use http://localhost:<port>.`);
  }
  if (!LOCAL_HOSTS.has(parsed.hostname.toLowerCase())) {
    throw new Error(
      `Refusing to run Stagehand against non-local BASE_URL "${rawUrl}". ` +
        'This suite sends page text to Gemini and may only run against an isolated local stack ' +
        '(localhost, 127.0.0.1, or ::1) seeded with synthetic data.',
    );
  }
  return rawUrl.replace(/\/$/, '');
}

/** Stagehand v4 observe() returns { data: [...], metadata: {...} }. */
export function getObserveItems(result) {
  return Array.isArray(result?.data) ? result.data : [];
}

/** Dismiss the onboarding product tour when Stagehand observes a Skip/Next button. */
export async function dismissTourIfPresent(sh, instruction) {
  const result = await sh.observe(instruction);
  const items = getObserveItems(result);
  if (items.length > 0) {
    await sh.act('Click Skip on the onboarding product tour');
    return items.length;
  }
  return 0;
}

export function getGeminiApiKey() {
  const key = process.env.GEMINI_API_KEY || process.env.GOOGLE_GENERATIVE_AI_API_KEY || '';
  if (!key) {
    throw new Error(
      'Missing GEMINI_API_KEY (or GOOGLE_GENERATIVE_AI_API_KEY). Copy tests/stagehand/.env.example to tests/stagehand/.env and set your key.',
    );
  }
  return key;
}

export async function withStagehand(fn) {
  const baseUrl = assertLocalBaseUrl(BASE_URL);
  const apiKey = getGeminiApiKey();
  const browser = await localBrowser.launch({ headless: HEADLESS });
  let sh;
  try {
    sh = await Stagehand.create({
      browser,
      cache: true,
      selfHeal: true,
      model: {
        modelName: MODEL_NAME,
        apiKey,
      },
    });
    const page = (await browser.context.activePage()) || (await browser.context.newPage());
    await fn({ sh, page, baseUrl });
  } finally {
    if (sh) await sh.close().catch(() => {});
    await browser.close().catch(() => {});
  }
}
