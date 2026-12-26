import { test, expect, mockApi } from './fixtures.js';
import { candidate } from './mock-api.js';

const names = (page) => page.locator('table tbody tr td:nth-child(2) button').allInnerTexts();
// The phone list is in the DOM too (hidden at desktop width): scope row controls to the table
const table = (page) => page.locator('table');
const ring = (page, label) => page.getByText(label, { exact: true }).locator('..');

test.beforeEach(async ({ page }) => {
  await page.goto('/jobs/job-1');
  await expect(page.getByRole('row', { name: /Asha Example/ })).toBeVisible();
});

test('lists candidates with scores; missing scores show "—", never 0%', async ({ page }) => {
  const ben = page.getByRole('row', { name: /Ben Example/ });
  await expect(ben.getByRole('img', { name: 'Role match: not available' })).toBeVisible();
  await expect(ben.getByRole('img', { name: 'Credibility: not available' })).toBeVisible();
  await expect(ben).not.toContainText('0%');

  const cara = page.getByRole('row', { name: /Cara Example/ });
  await expect(cara.getByRole('img', { name: 'Role match: 82%' })).toBeVisible();
  await expect(cara.getByLabel('Needs manual review')).toBeVisible(); // 40 < 60

  // Averages leave Ben out: (45 + 82) / 2 and (71 + 40) / 2, not divided by 3
  await expect(ring(page, 'Top match')).toContainText('82%');
  await expect(ring(page, 'Avg match')).toContainText('64%');
  await expect(ring(page, 'Avg credibility')).toContainText('56%');
  await expect(page.getByText(/Strong matches/).locator('..')).toContainText('1');
  await expect(page.getByText('Need manual review').locator('..')).toContainText('1');
});

test('sorts by role match (unscored last), credibility and name', async ({ page }) => {
  expect(await names(page)).toEqual(['Cara Example', 'Asha Example', 'Ben Example']);
  await page.getByRole('button', { name: 'Credibility' }).click();
  expect(await names(page)).toEqual(['Asha Example', 'Cara Example', 'Ben Example']);
  await page.getByRole('button', { name: 'Candidate' }).click();
  expect(await names(page)).toEqual(['Asha Example', 'Ben Example', 'Cara Example']);
});

test('filters by status and search', async ({ page }) => {
  const filter = page.getByRole('tablist', { name: 'Filter by status' });
  await filter.getByRole('tab', { name: /Shortlisted/ }).click();
  expect(await names(page)).toEqual(['Ben Example']);
  await filter.getByRole('tab', { name: /All/ }).click();

  await page.getByRole('searchbox', { name: 'Search name or email' }).fill('cara@');
  expect(await names(page)).toEqual(['Cara Example']);
  await page.getByRole('searchbox').fill('nobody');
  await expect(page.getByText('No matching candidates')).toBeVisible();
  await page.getByRole('button', { name: 'Clear filters' }).click();
  expect(await names(page)).toHaveLength(3);
});

test('changes status from the table and sends it to the API', async ({ page, api }) => {
  await table(page).getByLabel('Status for Asha Example').selectOption('Shortlisted');
  await expect(page.getByText('Moved to Shortlisted').first()).toBeVisible();
  expect(api.calls).toContainEqual(expect.objectContaining({
    method: 'PUT', path: '/api/v1/jobs/job-1/candidates/c-asha/status', body: { status: 'Shortlisted' },
  }));
});

test('candidate modal: opens, shows "—" for missing scores, changes status, closes with focus back', async ({ page, api }) => {
  const opener = table(page).getByRole('button', { name: 'Ben Example', exact: true });
  await opener.click();
  const dialog = page.getByRole('dialog', { name: 'Ben Example' });
  await expect(dialog).toBeVisible();
  await expect(page).toHaveURL(/candidate=c-ben/);

  // Rings and the unscored skill: "—", not 0% or 0.0/10
  await expect(dialog.getByText('Role match', { exact: true }).locator('..')).toContainText('—');
  await expect(dialog.getByText('Credibility', { exact: true }).locator('..')).toContainText('—');
  await expect(dialog.getByText('GitHub', { exact: true }).first().locator('..')).toContainText('—');
  const skill = dialog.getByRole('listitem').filter({ hasText: 'Python' });
  await expect(skill).toContainText('—');
  await expect(skill).not.toContainText('0.0');
  await expect(dialog).not.toContainText(/\b0%/);

  // Focus is inside the dialog
  expect(await dialog.evaluate((el) => el.contains(document.activeElement))).toBe(true);

  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(page).not.toHaveURL(/candidate=/);
  await expect(opener).toBeFocused();

  // Status change from the modal footer
  await opener.click();
  await dialog.getByLabel('Status').selectOption('Interview');
  await expect(table(page).getByLabel('Status for Ben Example')).toHaveValue('Interview');
  expect(api.calls).toContainEqual(expect.objectContaining({ method: 'PUT', body: { status: 'Interview' } }));
  await dialog.getByRole('button', { name: 'Close' }).click();
  await expect(dialog).toBeHidden();
});

test('candidate modal shows a real skill score', async ({ page }) => {
  await table(page).getByRole('button', { name: 'Asha Example', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Asha Example' });
  await expect(dialog.getByRole('listitem').filter({ hasText: 'PostgreSQL' })).toContainText('4.0/10');
  await dialog.getByRole('button', { name: 'Close' }).click();
  await expect(dialog).toBeHidden();
});

test('removes a candidate after confirming', async ({ page, api }) => {
  await table(page).getByRole('button', { name: 'Remove Ben Example' }).click();
  const confirm = page.getByRole('alertdialog', { name: /Remove Ben Example from this job/ });
  await expect(confirm).toBeVisible();
  await confirm.getByRole('button', { name: 'Remove candidate' }).click();
  await expect(confirm).toBeHidden();
  await expect(page.getByRole('row', { name: /Ben Example/ })).toHaveCount(0);
  expect(api.calls).toContainEqual(expect.objectContaining({ method: 'DELETE', path: '/api/v1/jobs/job-1/candidates/c-ben' }));
  // The Remove button that opened the dialog went with the row: focus lands on the page heading, not <body>
  await expect(page.locator('main h1')).toBeFocused();
});

test('cancelling the remove confirmation keeps the candidate', async ({ page, api }) => {
  await table(page).getByRole('button', { name: 'Remove Ben Example' }).click();
  await page.getByRole('alertdialog').getByRole('button', { name: 'Cancel' }).click();
  await expect(page.getByRole('row', { name: /Ben Example/ })).toBeVisible();
  expect(api.calls.some((c) => c.method === 'DELETE')).toBe(false);
});

test('a job with more candidates than one page shows all of them', async ({ page }) => {
  const many = Array.from({ length: 1203 }, (_, i) => candidate({
    candidate_id: `c-${i}`, name: `Person ${String(i).padStart(4, '0')}`, email: `p${i}@example.com` }));
  const api = await mockApi(page, { candidates: many });
  await page.goto('/jobs/job-1');
  await page.getByPlaceholder('Search name or email').first().fill('Person 1202');
  await expect(page.getByRole('row', { name: /Person 1202/ })).toBeVisible();
  const pages = api.calls.filter((c) => c.path === '/api/v1/jobs/job-1/candidates').map((c) => c.query);
  expect(new Set(pages)).toEqual(new Set(['?limit=500', '?limit=500&after=c-499', '?limit=500&after=c-999']));
});

test('moving a revealed candidate back to screening shows the pseudonym at once', async ({ page }) => {
  const api = await mockApi(page, { candidates: [candidate({ candidate_id: 'c-asha', name: 'Asha Example', status: 'Interview',
    identity_revealed: { by: 'dev-user', at: '2026-11-26T10:00:00Z', reason: 'Moved to Interview' } })] });
  await page.reload();
  const status = table(page).getByLabel('Status for Asha Example');
  await expect(status).toHaveValue('Interview');
  // What the server answers from now on
  api.state.candidates = [candidate({ candidate_id: 'c-asha', name: 'Candidate 1A2B', identity_hidden: true })];
  await status.selectOption('Under Review');
  await expect(page.getByRole('row', { name: /Candidate 1A2B/ })).toBeVisible();
  await expect(page.getByText('Asha Example')).toHaveCount(0);
});

test('an open dossier drops the cover letter and project reviews it loaded once the identity is hidden again', async ({ page }) => {
  const api = await mockApi(page, { candidates: [candidate({ candidate_id: 'c-asha', name: 'Asha Example', status: 'Interview',
    identity_revealed: { by: 'dev-user', at: '2026-11-26T10:00:00Z', reason: 'Moved to Interview' } })] });
  let who = 'Asha Example';
  let reviewLoads = 0;
  const reply = (route, body) => route.fulfill({
    status: 200, contentType: 'application/json', headers: { 'access-control-allow-origin': '*' }, body: JSON.stringify(body) });
  await page.route(/\/cover-letter$/, (route) => reply(route, { cover_letter: { text: `Regards, ${who}`, source: 'pasted', analysis_status: 'unavailable' } }));
  await page.route(/\/project-reviews$/, (route) => { reviewLoads += 1; return reply(route, { reviews: [], discrepancies: [], max_projects: 3, max_pages: 3 }); });
  await page.goto('/jobs/job-1?candidate=c-asha');
  const dialog = page.getByRole('dialog');
  await expect(dialog).toContainText('Regards, Asha Example');
  const before = reviewLoads;
  who = 'Candidate 1A2B';
  api.state.candidates = [candidate({ candidate_id: 'c-asha', name: 'Candidate 1A2B', identity_hidden: true })];
  await dialog.getByLabel(/Status/).first().selectOption('Under Review');
  await expect(dialog.getByText(/Blind screening on/)).toBeVisible();
  await expect(dialog).not.toContainText('Asha Example');
  await expect.poll(() => reviewLoads).toBeGreaterThan(before);
});
