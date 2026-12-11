import { test, expect } from './fixtures.js';

test('product tour traps Tab, closes on Escape, and restores focus', async ({ page }) => {
  await page.goto('/dashboard');
  await expect(page.getByRole('heading', { name: 'Overview' })).toBeVisible();

  const jobsLink = page.locator('[data-tour="jobs"]:visible').first();
  await jobsLink.focus();
  await expect(jobsLink).toBeFocused();

  await page.evaluate(() => window.dispatchEvent(new CustomEvent('resumeai:tour')));

  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText('Step 1 of 5');

  // Repeated Tab presses must stay inside the tour dialog rather than reaching background controls
  for (let i = 0; i < 6; i += 1) {
    await page.keyboard.press('Tab');
    const inside = await dialog.evaluate((el) => el.contains(document.activeElement));
    expect(inside).toBe(true);
  }

  // Shift+Tab also stays trapped inside the dialog
  await page.keyboard.press('Shift+Tab');
  const insideAfterShift = await dialog.evaluate((el) => el.contains(document.activeElement));
  expect(insideAfterShift).toBe(true);

  // Escape dismisses the tour and restores focus to the control focused before opening
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(jobsLink).toBeFocused();
});
