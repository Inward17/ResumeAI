import { test, expect, expectNoHorizontalScroll } from './fixtures.js';

// Phone width: the pipeline shows a card list instead of the table
test.use({ viewport: { width: 375, height: 812 } });

test.beforeEach(async ({ page }) => {
  await page.goto('/jobs/job-1');
  await expect(page.locator('ul.md\\:hidden').getByText('Asha Example')).toBeVisible();
});

test('text fields are 16px on phones, so iOS Safari does not zoom on focus', async ({ page }) => {
  const search = page.getByRole('searchbox', { name: 'Search name or email' });
  await search.focus();
  expect(await search.evaluate((el) => getComputedStyle(el).fontSize)).toBe('16px');
  const status = page.locator('ul.md\\:hidden').getByLabel('Status for Asha Example');
  expect(await status.evaluate((el) => getComputedStyle(el).fontSize)).toBe('16px');
  await expectNoHorizontalScroll(page);
});

test('candidate cards work with the keyboard alone at phone width', async ({ page }) => {
  const list = page.locator('ul.md\\:hidden');
  const open = list.getByRole('button', { name: /^Asha Example/ });
  const status = list.getByLabel('Status for Asha Example');

  // Tab from the search box reaches the card, then its status control, in reading order
  await page.getByRole('searchbox', { name: 'Search name or email' }).focus();
  for (let i = 0; i < 25 && !(await open.evaluate((el) => el === document.activeElement)); i += 1) {
    await page.keyboard.press('Tab');
  }
  await expect(open).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(status).toBeFocused();

  // Enter on the card opens the candidate; Escape closes it and focus comes back
  await page.keyboard.press('Shift+Tab');
  await page.keyboard.press('Enter');
  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(open).toBeFocused();
});
