// Files that couldn't be used are named, with the reason
import { test, expect, mockApi } from './fixtures.js';
import { API_URL, job } from './mock-api.js';

const json = (route, body) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });

test('failed and skipped files show their name and reason', async ({ page }) => {
  await page.route(`${API_URL}/api/v1/jobs/*/tasks`, (r) => json(r, {
    counts: { queued: 0, processing: 0, done: 0, failed: 1, total: 1 }, unpaired_cover_letters: 0,
    tasks: [{ task_id: 't', status: 'failed', original_filename: 'scan.pdf', error: 'It looks scanned.' }],
  }));
  await page.route(`${API_URL}/api/v1/jobs/*/upload`, (r) => json(r, {
    saved: [{ filename: 'ok.txt' }], skipped: [{ filename: 'notes.pdf', reason: 'not a valid .pdf file' }],
  }));
  await page.goto('/jobs/job-1');
  await expect(page.getByText('scan.pdf: It looks scanned.')).toBeVisible();
  await page.locator('input[type=file]').first().setInputFiles([
    { name: 'ok.txt', mimeType: 'text/plain', buffer: Buffer.from('a') }, { name: 'notes.pdf', mimeType: 'application/pdf', buffer: Buffer.from('b') }]);
  await expect(page.getByText('1 file was not uploaded.')).toBeVisible();
  await expect(page.getByText('notes.pdf: not a valid .pdf file')).toBeVisible();
});

test('a closed job offers no upload', async ({ page }) => {
  await mockApi(page, { jobs: [job({ status: 'Closed', is_active: false })] });
  await page.goto('/jobs/job-1');
  await expect(page.getByRole('row', { name: /Asha Example/ })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Upload resumes' })).toHaveCount(0);
});

test('a new failure shows after an earlier one was dismissed and retried', async ({ page }) => {
  let failed = [];
  await page.route(`${API_URL}/api/v1/jobs/*/tasks`, (r) => json(r, {
    counts: { queued: 0, processing: 0, done: 0, failed: failed.length, total: failed.length }, unpaired_cover_letters: 0,
    tasks: failed.map((name) => ({ task_id: `id-${name}`, status: 'failed', original_filename: name, error: 'It looks scanned.' })),
  }));
  failed = ['old.pdf', 'second.pdf'];
  await page.goto('/jobs/job-1');
  await page.getByRole('button', { name: 'Dismiss' }).click();
  await expect(page.getByText('old.pdf')).toHaveCount(0);
  failed = ['new.pdf', 'second.pdf']; // same number as before: old.pdf is gone, new.pdf failed since
  await page.reload();
  await expect(page.getByText('1 resume could not be processed.')).toBeVisible();
  await expect(page.getByText('new.pdf: It looks scanned.')).toBeVisible();
  await expect(page.getByText('second.pdf')).toHaveCount(0);
});
