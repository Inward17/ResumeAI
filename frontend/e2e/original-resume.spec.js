import { test, expect, mockApi } from './fixtures.js';
import { candidate } from './mock-api.js';

test('original resume: downloads under its own name; no button when the file was not kept', async ({ page }) => {
  await mockApi(page, { candidates: [
    candidate({ candidate_id: 'c-asha', name: 'Asha Example', original_file: 'Asha CV.pdf' }),
    candidate({ candidate_id: 'c-ben', name: 'Ben Example', original_file: null }),
  ] });
  await page.goto('/jobs/job-1');
  const open = (name) => page.locator('table').getByRole('button', { name, exact: true }).click();

  await open('Asha Example');
  const download = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Original resume' }).click();
  expect((await download).suggestedFilename()).toBe('Asha CV.pdf');
  await page.keyboard.press('Escape');

  await open('Ben Example');
  await expect(page.getByRole('dialog')).toContainText('Ben Example');
  await expect(page.getByRole('button', { name: 'Original resume' })).toHaveCount(0);
});
