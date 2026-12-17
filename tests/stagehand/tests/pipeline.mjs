import assert from 'node:assert/strict';
import { z } from 'zod';
import { withStagehand } from '../stagehand.config.mjs';

await withStagehand(async ({ sh, page, baseUrl }) => {
  console.log(`[pipeline] Testing sample pipeline & candidate dossier at ${baseUrl}`);
  await page.goto(`${baseUrl}/dashboard`, { waitUntil: 'networkidle' });

  const tour = await sh.observe('Look for a Skip button in an onboarding product tour');
  if (Array.isArray(tour) && tour.length > 0) {
    await sh.act('Click Skip on the onboarding product tour');
  }

  const sampleBtn = page.getByRole('button', { name: 'Try a sample pipeline' });
  if (await sampleBtn.count()) {
    await sampleBtn.first().click();
    await new Promise((r) => setTimeout(r, 2500));
  } else {
    await sh.act('Navigate to Jobs and open the first available job');
    await new Promise((r) => setTimeout(r, 1500));
  }

  const currentUrl = await page.url();
  if (String(currentUrl).endsWith('/dashboard')) {
    await sh.act('Open the sample job from Jobs');
    await new Promise((r) => setTimeout(r, 1500));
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
