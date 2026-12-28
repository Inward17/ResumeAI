// "Not available" is never shown as 0%: interviews, dashboard and reports
import { test, expect, mockApi } from './fixtures.js';
import { job, candidates, report } from './mock-api.js';

const stat = (page, label) => page.getByText(label, { exact: true }).first().locator('..');

test('interviews: unscored candidate shows "—" and is left out of the average', async ({ page }) => {
  await page.goto('/interviews');
  // Ben (no score) and Cara (82): the average is 82%, not 41%
  await expect(stat(page, 'Avg role match')).toContainText('82%');
  const ben = page.getByRole('button', { name: /Ben Example/ }).locator('xpath=ancestor::*[.//dl][1]');
  await expect(ben.getByText('Role match', { exact: true }).locator('..')).toContainText('—');
  await expect(ben.getByText('Credibility', { exact: true }).locator('..')).toContainText('—');
  await expect(ben).not.toContainText(/\b0%/);
});

test('interviews: average is "—" when nobody has a score', async ({ page }) => {
  await mockApi(page, { candidates: candidates().map((c) => ({ ...c, jd_match_score: null, verification_score: null })) });
  await page.goto('/interviews');
  await expect(stat(page, 'Avg role match')).toContainText('—');
});

test('candidate scores the API sends as non-numbers show "—"', async ({ page }) => {
  const list = candidates();
  list[0].jd_match_score = '';
  list[0].verification_score = 'n/a';
  await mockApi(page, { candidates: list });
  await page.goto('/jobs/job-1');
  const asha = page.getByRole('row', { name: /Asha Example/ });
  await expect(asha.getByRole('img', { name: 'Role match: not available' })).toBeVisible();
  await expect(asha.getByRole('img', { name: 'Credibility: not available' })).toBeVisible();
});

test('dashboard: shortlist rate is "—" with no candidates, a real rate otherwise', async ({ page }) => {
  await mockApi(page, { jobs: [job({ total_candidates: 0, screened: 0, shortlisted: 0 })] });
  await page.goto('/dashboard');
  await expect(stat(page, 'Shortlist rate')).toContainText('—');

  await mockApi(page);
  await page.reload();
  await expect(stat(page, 'Shortlist rate')).toContainText('33%');
});

test('reports: missing values show "—" and survive a filter change', async ({ page, api }) => {
  await page.goto('/reports');
  const check = async () => {
    await expect(stat(page, 'Time to shortlist')).toContainText('—');
    await expect(page.getByText('Low credibility (under 60)').locator('..')).toContainText('—');
    await expect(page.getByText('Resume uploads failed').locator('..')).toContainText('—');
    await expect(page.getByText('No candidates to move on to Interview yet')).toBeVisible();
    const jobRow = page.getByRole('table', { name: 'Job health' }).getByRole('row', { name: /Backend Engineer/ });
    await expect(jobRow.getByRole('cell').nth(3)).toHaveText('—');
    // A real 0 still shows as 0%
    await expect(page.getByText('Verification red flags').locator('..')).toContainText('0%');
  };
  await check();

  await page.getByLabel('Job', { exact: true }).selectOption('job-1');
  await expect.poll(() => api.calls.some((c) => c.path === '/api/reports/overview' && c.query.includes('job_id=job-1'))).toBe(true);
  await check();
});

test('reports: real percentages are shown', async ({ page }) => {
  const r = report();
  r.screening = { ...r.screening, scored: 2, low_credibility: 1, low_credibility_pct: 50 };
  await mockApi(page, { report: r });
  await page.goto('/reports');
  await expect(page.getByText('Low credibility (under 60)').locator('..')).toContainText('50%');
});
