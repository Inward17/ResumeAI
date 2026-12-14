import { test, expect, expectNoHorizontalScroll } from './fixtures.js';

test('homepage loads and links signed-in users to the dashboard', async ({ page, api }) => {
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1 })).toContainText('Hire on evidence');
  await page.getByRole('link', { name: 'Open dashboard' }).first().click();
  await expect(page).toHaveURL(/\/dashboard$/);
  await expect(page.getByRole('heading', { name: 'Overview' })).toBeVisible();
  expect(api.unhandled).toEqual([]);
});

test('sign-in bypass goes straight to the app, and /login redirects there', async ({ page }) => {
  await page.goto('/login');
  await expect(page).toHaveURL(/\/dashboard$/);
  await expect(page.getByText('Backend Engineer').first()).toBeVisible();
});

test('unknown address shows Page not found and is noindex; public pages are indexable', async ({ page }) => {
  await page.goto('/no-such-page');
  await expect(page.getByRole('heading', { name: 'Page not found' })).toBeVisible();
  await expect(page.locator('meta[name="robots"]')).toHaveAttribute('content', 'noindex');
  await page.getByRole('link', { name: 'Back to home' }).click();
  await expect(page.getByRole('heading', { level: 1 })).toContainText('Hire on evidence');
  await expect(page.locator('meta[name="robots"]')).toHaveCount(0);
});

test('every settings tab renders', async ({ page }) => {
  await page.goto('/settings');
  const nav = page.getByRole('navigation', { name: 'Settings sections' });
  const tabs = [
    ['General', 'Strong role match'],
    ['Team', 'Local Developer'],
    ['AI', "Today's usage"],
    ['Integrations', 'Google Calendar'],
    ['API keys', 'MCP'],
    ['Plan & usage', 'Current plan'],
  ];
  for (const [tab, content] of tabs) {
    await nav.getByRole('button', { name: tab, exact: true }).click();
    await expect(nav.getByRole('button', { name: tab, exact: true })).toHaveAttribute('aria-current', 'page');
    await expect(page.getByRole('main').getByText(content).first()).toBeVisible();
  }
});

test.describe('375px phone layout', () => {
  test.use({ viewport: { width: 375, height: 812 } });

  for (const path of ['/', '/dashboard', '/jobs', '/jobs/job-1', '/interviews', '/reports', '/settings']) {
    test(`no horizontal scroll on ${path}`, async ({ page }) => {
      await page.goto(path);
      await page.waitForLoadState('networkidle');
      await expect(page.locator('[aria-busy="true"]')).toHaveCount(0);
      await expectNoHorizontalScroll(page);
    });
  }
});

// App pages scroll inside <main>; the document itself must never grow taller than the window
// (absolutely positioned sr-only captions once escaped the scroller and added blank page below).
for (const path of ['/dashboard', '/jobs/job-1', '/reports', '/settings']) {
  test(`page itself does not scroll vertically on ${path}`, async ({ page }) => {
    await page.goto(path);
    await page.waitForLoadState('networkidle');
    await expect(page.locator('[aria-busy="true"]')).toHaveCount(0);
    const overflow = await page.evaluate(() => document.documentElement.scrollHeight - window.innerHeight);
    expect(overflow).toBeLessThanOrEqual(1);
  });
}
