import assert from 'node:assert/strict';
import { z } from 'zod';
import { dismissTourIfPresent, withStagehand } from '../stagehand.config.mjs';

await withStagehand(async ({ sh, page, baseUrl }) => {
  console.log(`[smoke] Testing public pages at ${baseUrl}`);

  await page.goto(`${baseUrl}/`, { waitUntil: 'networkidle' });
  const home = await sh.extract(
    'Extract the main hero heading and whether a sign-in or dashboard link is visible',
    z.object({
      heading: z.string(),
      hasPrimaryAction: z.boolean(),
    }),
  );
  assert.ok(home.data.heading.length > 0, 'Expected non-empty hero heading');
  assert.ok(home.data.hasPrimaryAction, 'Expected primary CTA / sign-in / dashboard link');

  await page.goto(`${baseUrl}/privacy`, { waitUntil: 'networkidle' });
  const privacy = await sh.extract(
    'Extract the page title heading on the privacy notice page',
    z.object({ heading: z.string() }),
  );
  assert.match(privacy.data.heading, /privacy/i);

  await page.goto(`${baseUrl}/terms`, { waitUntil: 'networkidle' });
  const terms = await sh.extract(
    'Extract the page title heading on the terms of use page',
    z.object({ heading: z.string() }),
  );
  assert.match(terms.data.heading, /terms/i);

  await page.goto(`${baseUrl}/this-route-does-not-exist`, { waitUntil: 'networkidle' });
  const notFound = await sh.extract(
    'Check if this is a Page not found screen with a link back to home',
    z.object({ isNotFound: z.boolean(), hasHomeLink: z.boolean() }),
  );
  assert.ok(notFound.data.isNotFound && notFound.data.hasHomeLink, 'Expected NotFound page');

  console.log('[smoke] Testing signed-in navigation, tour, reports, and settings');
  await page.goto(`${baseUrl}/dashboard`, { waitUntil: 'networkidle' });

  const tourMatches = await dismissTourIfPresent(
    sh,
    'Look for a Skip or Next button in an onboarding product tour',
  );
  console.log(`[smoke] Product tour observe matches: ${tourMatches}`);

  await sh.act('Navigate to Reports using the sidebar navigation');
  await new Promise((r) => setTimeout(r, 500));
  const reports = await sh.extract(
    'Extract the main heading of the Reports page',
    z.object({ heading: z.string() }),
  );
  assert.match(reports.data.heading, /report/i);

  await sh.act('Navigate to Settings using the sidebar navigation');
  await new Promise((r) => setTimeout(r, 500));
  const settings = await sh.extract(
    'Extract the main heading and count the section navigation buttons (e.g. General, Team, AI, Integrations, API keys, Plan & usage, Data retention, Activity) on the Settings page',
    z.object({ heading: z.string(), sectionCount: z.number() }),
  );
  assert.match(settings.data.heading, /setting/i);
  assert.ok(settings.data.sectionCount >= 1, 'Expected settings sections to render');

  console.log('[smoke] All Stagehand smoke assertions passed.');
});
