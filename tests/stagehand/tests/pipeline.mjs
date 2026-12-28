import assert from 'node:assert/strict';
import { z } from 'zod';
import { SAMPLE_JOB_ID, dismissTourIfPresent, withStagehand } from '../stagehand.config.mjs';

const SAMPLE_JOB_TITLE = 'Backend Engineer (Python) · Sample';
const SAMPLE_BANNER_TEXT = 'These candidates are fictional and already screened';

async function waitForUrlMatch(page, pattern, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (pattern.test(String(await page.url()))) return;
    await new Promise((r) => setTimeout(r, 250));
  }
  throw new Error(`Timed out waiting for URL matching ${pattern}; got ${await page.url()}`);
}

async function waitForVisible(locator, timeoutMs = 10000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if ((await locator.count()) > 0 && (await locator.first().isVisible())) return true;
    await new Promise((r) => setTimeout(r, 250));
  }
  return false;
}

async function dismissTourDeterministic(page) {
  const skipBtn = page.getByRole('button', { name: 'Skip' });
  if ((await skipBtn.count()) > 0 && (await skipBtn.first().isVisible())) {
    await skipBtn.first().click();
    return true;
  }
  return false;
}

async function assertSampleBannerVisible(page) {
  const sampleBanner = page.getByText(SAMPLE_BANNER_TEXT);
  if (!(await waitForVisible(sampleBanner, 10000))) {
    throw new Error(
      'Refusing to send candidate rows or dossier context to Gemini: the open job is missing ' +
        'the Sample job banner ("These candidates are fictional and already screened"). ' +
        'Point BASE_URL at an isolated local workspace seeded with synthetic sample data.',
    );
  }
}

await withStagehand(async ({ sh, page, baseUrl }) => {
  console.log(`[pipeline] Testing isolated sample pipeline & candidate dossier at ${baseUrl}`);

  if (SAMPLE_JOB_ID) {
    await page.goto(`${baseUrl}/jobs/${encodeURIComponent(SAMPLE_JOB_ID)}`, { waitUntil: 'networkidle' });
    // Dismiss any tour overlay deterministically and verify the sample banner BEFORE any Stagehand/Gemini call
    await dismissTourDeterministic(page);
    await assertSampleBannerVisible(page);
    const tourMatches = await dismissTourIfPresent(
      sh,
      'Look for a Skip button in an onboarding product tour',
    );
    console.log(`[pipeline] Product tour observe matches: ${tourMatches}`);
  } else {
    await page.goto(`${baseUrl}/dashboard`, { waitUntil: 'networkidle' });
    const tourMatches = await dismissTourIfPresent(
      sh,
      'Look for a Skip button in an onboarding product tour',
    );
    console.log(`[pipeline] Product tour observe matches: ${tourMatches}`);

    const sampleBtn = page.getByRole('button', { name: 'Try a sample pipeline' });
    if (await sampleBtn.count()) {
      await sampleBtn.first().click();
      await waitForUrlMatch(page, /\/jobs\/[^/]+$/);
    } else {
      await page.goto(`${baseUrl}/jobs`, { waitUntil: 'networkidle' });
      const sampleJobLink = page.getByRole('link', { name: SAMPLE_JOB_TITLE });
      if ((await sampleJobLink.count()) === 0) {
        throw new Error(
          'No sample job found in this workspace. Seed an isolated local workspace with the ' +
            'sample job ("Try a sample pipeline") or set SAMPLE_JOB_ID. Refusing to fall back to an arbitrary job.',
        );
      }
      await sampleJobLink.first().click();
      await waitForUrlMatch(page, /\/jobs\/[^/]+$/);
    }

    // Deterministic guard before any candidate rows or dossier text are sent to Gemini
    await assertSampleBannerVisible(page);
  }

  const pipeline = await sh.extract(
    'Extract the visible candidate rows from the pipeline (up to 5)',
    z.object({
      candidates: z.array(
        z.object({
          name: z.string(),
          status: z.string(),
          scoreDisplay: z.string(),
        }),
      ),
    }),
  );
  assert.ok(pipeline.data.candidates.length > 0, 'Expected at least 1 candidate in the pipeline');

  await sh.act('Click on the first candidate to open their candidate dossier');
  await new Promise((r) => setTimeout(r, 800));

  const dossier = await sh.extract(
    'Extract the candidate name and whether verification or evidence details are visible in the dossier',
    z.object({
      candidateName: z.string(),
      hasVerificationSection: z.boolean(),
    }),
  );
  assert.ok(dossier.data.candidateName.length > 0, 'Expected candidate name in dossier');
  assert.ok(dossier.data.hasVerificationSection, 'Expected verification/evidence section in dossier');

  console.log(`[pipeline] Verified ${pipeline.data.candidates.length} candidates and dossier for "${dossier.data.candidateName}".`);
});
