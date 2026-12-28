import { test, expect, mockApi } from './fixtures.js';
import { API_URL, candidate } from './mock-api.js';

const json = (route, body, status = 200) =>
  route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });

test('restricted role (interviewer) hides job creation, upload, status change and removal', async ({ page }) => {
  await mockApi(page);
  await page.route(`${API_URL}/api/org`, (route) =>
    json(route, {
      id: 'org-1',
      name: 'E2E Workspace',
      role: 'interviewer',
      me: 'dev-user',
      permissions: ['candidate.view', 'interview.questions', 'evaluation.write', 'fact_check'],
      members: [{ uid: 'dev-user', email: 'dev@localhost', name: 'Local Developer', role: 'interviewer' }],
      invites: [],
    }),
  );

  await page.goto('/jobs');
  await expect(page.getByText('Backend Engineer')).toBeVisible();
  await expect(page.getByRole('button', { name: /New job|Create job/i })).toHaveCount(0);

  await page.goto('/jobs/job-1');
  await expect(page.getByRole('row', { name: /Asha Example/ })).toBeVisible();
  await expect(page.getByRole('button', { name: /Upload resumes|Choose files/i })).toHaveCount(0);
  await expect(page.locator('table').getByLabel('Status for Asha Example')).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Remove Asha Example' })).toHaveCount(0);
});

test('resume upload: surfaces server rejection and accepts valid file with task feedback', async ({ page }) => {
  const api = await mockApi(page);
  let taskState = {
    counts: { queued: 0, processing: 0, done: 3, failed: 0, total: 3 },
    tasks: [],
    unpaired_cover_letters: 0,
  };

  await page.route(`${API_URL}/api/v1/jobs/job-1/tasks`, (route) => json(route, taskState));
  await page.route(`${API_URL}/api/v1/jobs/job-1/upload`, (route) => {
    const body = route.request().postData() || '';
    if (body.includes('bad.exe')) {
      return json(route, { detail: 'Unsupported file type: exe' }, 400);
    }
    taskState = {
      counts: { queued: 0, processing: 0, done: 3, failed: 1, total: 4 },
      tasks: [{ task_id: 't-fail', status: 'failed', original_filename: 'corrupt.pdf' }],
      unpaired_cover_letters: 0,
    };
    return json(route, { status: 'accepted', saved: [{ filename: 'synthetic.txt', candidate_id: 'c-new' }] });
  });

  await page.goto('/jobs/job-1');
  await expect(page.getByRole('row', { name: /Asha Example/ })).toBeVisible();

  const fileInput = page.locator('input[type="file"]');

  // Invalid upload rejected by backend -> error toast, existing candidates intact
  await fileInput.setInputFiles({
    name: 'bad.exe',
    mimeType: 'application/octet-stream',
    buffer: Buffer.from('MZ-fake'),
  });
  await expect(page.getByText('Upload failed').first()).toBeVisible();
  await expect(page.getByText('Unsupported file type: exe').first()).toBeVisible();
  await expect(page.getByRole('row', { name: /Asha Example/ })).toBeVisible();

  // Valid upload accepted -> success toast and failed-task banner surfaced
  await fileInput.setInputFiles({
    name: 'synthetic.txt',
    mimeType: 'text/plain',
    buffer: Buffer.from('Synthetic candidate resume for E2E'),
  });
  await expect(page.getByText('1 resume uploaded').first()).toBeVisible();
  await expect(page.getByText(/1 resume could not be processed/i)).toBeVisible();
  expect(api.unhandled).toEqual([]);
});

test('candidate verification: failed external checks and LinkedIn unavailable never show Verified or 0%', async ({ page }) => {
  await mockApi(page, {
    candidates: [
      candidate({
        candidate_id: 'c-ext-fail',
        name: 'Devon Synthetic',
        email: 'devon@example.com',
        jd_match_score: 72,
        verification_score: null,
        linkedin_url: 'https://linkedin.com/in/devon-synthetic',
        verification_status: {
          github: 'unverified',
          linkedin: 'unverified',
          webCheck: 'unverified',
          sources: {
            github: 'rate_limited',
            linkedin: 'unavailable',
            webCheck: 'failed',
          },
          discrepancies: [],
        },
      }),
    ],
  });

  await page.goto('/jobs/job-1');
  await page.locator('table').getByRole('button', { name: 'Devon Synthetic', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Devon Synthetic' });
  await expect(dialog).toBeVisible();

  // Credibility missing -> "—", never 0%
  await expect(dialog.getByText('Credibility', { exact: true }).locator('..')).toContainText('—');
  await expect(dialog).not.toContainText(/\b0%/);

  // Explicit non-verified states when external verification fails (including LinkedIn)
  await expect(dialog.getByText("Couldn't check (service busy)")).toBeVisible();
  await expect(dialog.getByText("Couldn't check (service unavailable)")).toBeVisible();
  await expect(dialog.getByText("Couldn't check", { exact: true })).toBeVisible();
  await expect(dialog.getByText('Verified', { exact: true })).toHaveCount(0);
});

test('JD generation: requires title, handles 503 outage without fake text, drafts for review before saving', async ({ page }) => {
  const api = await mockApi(page);
  let failProvider = true;

  await page.route(`${API_URL}/api/jobs/generate-description`, (route) => {
    if (failProvider) {
      return json(route, { detail: 'AI service is unavailable right now. Draft generation cannot run.' }, 503);
    }
    return json(route, {
      job_description: 'Draft description for synthetic Staff Engineer role.',
      required_skills: ['Python', 'Distributed Systems'],
      preferred_skills: ['Kafka'],
      inclusive_language_notes: [{ phrase: 'rockstar', suggestion: 'experienced engineer' }],
    });
  });

  await page.goto('/jobs');
  await page.getByRole('button', { name: /New job/i }).first().click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();

  await dialog.getByRole('button', { name: 'Write with AI' }).click();
  const generateBtn = dialog.getByRole('button', { name: 'Generate' });
  await expect(generateBtn).toBeDisabled();
  await expect(dialog.getByText('Add a job title first.')).toBeVisible();

  // Provider failure (503) -> alert shown, description left blank
  await dialog.getByLabel(/Job title/i).fill('Staff Engineer');
  await expect(generateBtn).toBeEnabled();
  await generateBtn.click();
  await expect(dialog.getByRole('alert')).toContainText('AI service is unavailable');
  await expect(dialog.getByLabel(/Job description/i)).toHaveValue('');

  // Provider recovers -> populates draft for human review without auto-saving
  failProvider = false;
  await generateBtn.click();
  await expect(dialog.getByLabel(/Job description/i)).toHaveValue('Draft description for synthetic Staff Engineer role.');
  await expect(dialog.getByText(/rockstar/)).toBeVisible();
  await expect(dialog.getByText(/experienced engineer/)).toBeVisible();
  expect(api.calls.some((c) => c.method === 'POST' && c.path === '/api/jobs')).toBe(false);
});

test('candidate deletion persists across reload and direct URL no longer opens deleted dossier', async ({ page }) => {
  await page.goto('/jobs/job-1');
  await page.locator('table').getByRole('button', { name: 'Remove Ben Example' }).click();
  await page.getByRole('alertdialog').getByRole('button', { name: 'Remove candidate' }).click();
  await expect(page.getByRole('row', { name: /Ben Example/ })).toHaveCount(0);

  await page.reload();
  await expect(page.getByRole('row', { name: /Asha Example/ })).toBeVisible();
  await expect(page.getByRole('row', { name: /Ben Example/ })).toHaveCount(0);

  await page.goto('/jobs/job-1?candidate=c-ben');
  await expect(page.getByRole('row', { name: /Asha Example/ })).toBeVisible();
  await expect(page.getByRole('dialog', { name: 'Ben Example' })).toHaveCount(0);
});

test('expired session (401) from jobs API fails cleanly without uncaught errors', async ({ page }) => {
  await mockApi(page);
  await page.route(`${API_URL}/api/jobs`, (route) => json(route, { detail: 'Invalid or expired token' }, 401));

  await page.goto('/jobs');
  await expect(page.getByText(/Could not load|Failed to fetch|error/i).first()).toBeVisible();
});
