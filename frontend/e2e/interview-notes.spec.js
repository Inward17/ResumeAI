// Interview notes survive a refresh, and an untouched evaluation isn't submitted by one click
import { test, expect } from './fixtures.js';
import { API_URL } from './mock-api.js';

const URL_ = '/jobs/job-1/candidates/c-asha/interview';
const reply = (route, body, status = 200) => route.fulfill({
  status, contentType: 'application/json', headers: { 'access-control-allow-origin': '*' }, body: JSON.stringify(body),
});
const preflight = { status: 204, headers: { 'access-control-allow-origin': '*', 'access-control-allow-headers': '*', 'access-control-allow-methods': '*' } };

test.beforeEach(async ({ page, api }) => {
  const id = api.state.candidates[0].candidate_id;
  api.url = URL_.replace('c-asha', id);
  api.submitted = [];
  const handle = (path, answer) => page.route((u) => u.href.startsWith(API_URL) && path.test(u.pathname), (route) => (
    route.request().method() === 'OPTIONS' ? route.fulfill(preflight) : answer(route)));
  await handle(/\/interview-questions/, (r) => reply(r, { questions: [{ id: 1, question: 'How do you shard a table?', tags: ['keys', 'rollback'] }] }));
  await handle(/\/evaluation$/, (r) => {
    if (r.request().method() === 'GET') return reply(r, { detail: 'No evaluation found' }, 404);
    api.submitted.push(r.request().postDataJSON());
    return reply(r, { status: 'success' });
  });
  await handle(/\/scorecards$/, (r) => reply(r, {
    template: [{ id: 'design', name: 'Design', anchors: ['', '', '', ''], weight: 1 }], mine: null, locked: false, others: [], interviewers: [],
  }));
  await handle(/\/scorecards\/mine$/, (r) => reply(r, { detail: 'down' }, 503)); // autosave fails: only the tab's copy is left
});

test('ticks and scorecard text are still there after a refresh', async ({ page, api }) => {
  await page.goto(api.url);
  await page.getByRole('button', { name: 'rollback' }).click();
  await page.getByRole('button', { name: 'Fill scorecard' }).click();
  await page.getByLabel(/Evidence/).fill('Explained the rollback plan step by step.');
  await page.reload();
  await expect(page.getByRole('button', { name: 'rollback' })).toHaveAttribute('aria-pressed', 'true');
  await expect(page.getByLabel(/Evidence/)).toHaveValue('Explained the rollback plan step by step.');
});

test('submitting with nothing ticked asks first', async ({ page, api }) => {
  await page.goto(api.url);
  await page.getByRole('button', { name: /Submit evaluation/ }).click();
  await expect(page.getByRole('alertdialog')).toContainText('nothing ticked');
  expect(api.submitted).toHaveLength(0);
  await page.getByRole('button', { name: 'Cancel' }).click();
  await page.getByRole('button', { name: 'keys' }).click();
  await page.getByRole('button', { name: /Submit evaluation/ }).click();
  await expect.poll(() => api.submitted.length).toBe(1);
  expect(api.submitted[0].questions[0].selected_tags).toEqual(['keys']);
});

test('text typed while an earlier draft is still saving is kept', async ({ page, api }) => {
  let release;
  const held = new Promise((resolve) => { release = resolve; });
  let saves = 0;
  await page.route((u) => u.href.startsWith(API_URL) && /\/scorecards\/mine$/.test(u.pathname), async (r) => {
    if (r.request().method() === 'OPTIONS') return r.fulfill(preflight);
    saves += 1;
    if (saves > 1) return reply(r, { detail: 'down' }, 503); // only the tab's copy holds the newer text
    await held;
    return reply(r, { mine: { status: 'draft', ratings: [], recommendation: null, summary: '' } });
  });
  await page.goto(api.url);
  await page.getByRole('button', { name: 'Fill scorecard' }).click();
  await page.getByLabel(/Evidence/).fill('First version.');
  await page.getByRole('button', { name: 'Close panel' }).click(); // saves on the way out
  await expect.poll(() => saves).toBe(1);
  await page.getByRole('button', { name: 'Fill scorecard' }).click();
  await page.getByLabel(/Evidence/).fill('Second, longer version.');
  const answered = page.waitForResponse((r) => r.url().endsWith('/scorecards/mine') && r.status() === 200);
  release();
  await answered;
  await page.reload();
  await expect(page.getByLabel(/Evidence/)).toHaveValue('Second, longer version.');
});

test('a submitted scorecard is locked while its changes are being sent', async ({ page, api }) => {
  let release;
  const held = new Promise((resolve) => { release = resolve; });
  const mine = { status: 'submitted', submitted_at: '2026-12-20T10:00:00Z', recommendation: 'yes', summary: 'Good.',
    ratings: [{ competency_id: 'design', rating: 3, evidence: 'Explained the rollback plan step by step.', question_ids: [] }] };
  const route = (path, answer) => page.route((u) => u.href.startsWith(API_URL) && path.test(u.pathname), (r) => (
    r.request().method() === 'OPTIONS' ? r.fulfill(preflight) : answer(r)));
  await route(/\/scorecards$/, (r) => reply(r, {
    template: [{ id: 'design', name: 'Design', anchors: ['', '', '', ''], weight: 1 }], mine, locked: false, others: [], interviewers: [] }));
  await route(/\/scorecards\/mine$/, async (r) => { await held; return reply(r, { mine: { ...mine, ...r.request().postDataJSON() } }); });
  await page.goto(api.url);
  await page.getByRole('button', { name: /scorecard/i }).first().click();
  const evidence = page.getByLabel(/Evidence/);
  await evidence.fill('Explained the rollback plan and its risks.');
  await page.getByRole('button', { name: 'Submit changes' }).click();
  await expect(evidence).toBeDisabled();
  release();
  await expect(evidence).toBeEnabled();
  await expect(evidence).toHaveValue('Explained the rollback plan and its risks.');
});

test('ticks made after leaving and reopening survive an earlier submission that ends late', async ({ page, api }) => {
  let release;
  const held = new Promise((resolve) => { release = resolve; });
  let sent = 0;
  await page.route((u) => u.href.startsWith(API_URL) && /\/evaluation$/.test(u.pathname), async (r) => {
    if (r.request().method() !== 'POST') return r.fallback();
    sent += 1;
    await held;
    return reply(r, { status: 'success' });
  });
  await page.goto('/jobs/job-1');
  await page.evaluate((url) => { window.history.pushState({}, '', url); window.dispatchEvent(new PopStateEvent('popstate')); }, api.url);
  await page.getByRole('button', { name: 'keys' }).click();
  await page.getByRole('button', { name: /Submit evaluation/ }).click();
  await expect.poll(() => sent).toBe(1);
  await page.goBack();
  await expect(page.getByRole('button', { name: /Submit evaluation/ })).toHaveCount(0);
  await page.goForward();
  await page.getByRole('button', { name: 'rollback' }).click();
  release();
  await expect(page.getByText('Evaluation submitted', { exact: true }).first()).toBeVisible();
  await expect(page).toHaveURL(new RegExp(`${api.url}$`));
  await page.reload();
  await expect(page.getByRole('button', { name: 'rollback' })).toHaveAttribute('aria-pressed', 'true');
});
