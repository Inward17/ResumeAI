import 'dotenv/config';
import { localBrowser, Stagehand } from '@browserbasehq/stagehand';

export const BASE_URL = (process.env.BASE_URL || 'http://localhost:3000').replace(/\/$/, '');
export const MODEL_NAME = process.env.STAGEHAND_MODEL || 'google/gemini-3.5-flash-lite';
export const HEADLESS = (process.env.STAGEHAND_HEADLESS || 'true').toLowerCase() !== 'false';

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
    await fn({ sh, page, baseUrl: BASE_URL });
  } finally {
    if (sh) await sh.close().catch(() => {});
    await browser.close().catch(() => {});
  }
}
