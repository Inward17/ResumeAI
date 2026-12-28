// A server failure must never look like missing or deleted data
import { test, expect, expectNoHorizontalScroll, mockApi } from './fixtures.js';
import { API_URL, candidate, job } from './mock-api.js';

const PAGES = [
  ['/dashboard', "Could not load your overview", 'Screen your first candidates'],
  ['/jobs', "Could not load your jobs", 'No jobs yet'],
  ['/jobs/job-1', "Could not load this job", 'Job not found'],
  ['/jobs/job-1/candidates/c-asha/interview', "Could not load this candidate", 'Candidate not found'],
  ['/interviews', "Could not load interview candidates", 'No interview candidates yet'],
];
for (const [path, message, wrong] of PAGES) {
  test(`outage on ${path} says so and can be retried`, async ({ page }) => {
    let down = true;
    await page.route(/interview-questions|\/evaluation$/, (r) => r.fulfill({ status: 200, contentType: 'application/json', body: '{"questions":[]}' }));
    await page.route((url) => url.href.startsWith(API_URL) && /^\/api\/(v1\/)?jobs/.test(url.pathname) && !/interview-questions|\/evaluation$/.test(url.pathname), (r) => (down
      ? r.fulfill({ status: 503, contentType: 'application/json', body: '{}' }) : r.fallback()));
    await page.goto(path);
    await expect(page.getByText(message)).toBeVisible();
    await expect(page.getByText(wrong)).toHaveCount(0);
    down = false;
    await page.getByRole('button', { name: 'Try again' }).first().click();
    await expect(page.getByText(message)).toHaveCount(0);
  });
}

test('a deleted job is still reported as not found, with a page heading', async ({ page }) => {
  await page.route(`${API_URL}/api/jobs/job-1`, (r) => r.fulfill({ status: 404, contentType: 'application/json', body: '{}' }));
  await page.goto('/jobs/job-1');
  await expect(page.getByRole('heading', { level: 1, name: 'Job not found' })).toBeVisible();
});

test('leaving a filled job form asks first; tabs are named', async ({ page }) => {
  await page.goto('/jobs');
  await expect(page).toHaveTitle('Jobs — HireCert');
  await page.getByRole('button', { name: 'New job' }).first().click();
  const title = page.getByRole('dialog', { name: 'New job' }).getByLabel(/Job title/);
  await title.fill('Data Analyst');
  await page.keyboard.press('Escape');
  const ask = page.getByRole('alertdialog', { name: 'Discard this job?' });
  await ask.getByRole('button', { name: 'Cancel' }).click();
  await expect(title).toHaveValue('Data Analyst');
  await page.keyboard.press('Escape');
  await ask.getByRole('button', { name: 'Discard' }).click();
  await expect(page.getByLabel(/Job title/)).toHaveCount(0);
});

for (const width of [375, 800, 1280]) {
  test(`one very long name leaves the status in view at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    await mockApi(page, { jobs: [job()], candidates: [candidate({ candidate_id: 'c-long', name: 'Longname'.repeat(20) })] });
    await page.goto('/jobs/job-1');
    const status = page.locator('select:visible').first();
    await expect(status).toBeVisible();
    await expectNoHorizontalScroll(page);
    if (width !== 800) { // tablets scroll the table inside its card
      const box = await status.boundingBox();
      expect(box.x + box.width).toBeLessThanOrEqual(width);
    }
  });
}

test('an address on a resume cannot add recipients or text to the email', async ({ page }) => {
  await mockApi(page, { jobs: [job()], candidates: [candidate({ candidate_id: 'c-x', name: 'X Example', email: 'a@example.com?bcc=b@example.com&body=x' })] });
  await page.goto('/jobs/job-1?candidate=c-x');
  await expect(page.locator('a[href^="mailto:"]').first()).toHaveAttribute('href', 'mailto:a@example.com%3Fbcc%3Db@example.com%26body%3Dx');
});
