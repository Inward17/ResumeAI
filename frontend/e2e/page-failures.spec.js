// When part of the app doesn't arrive, people see what happened and a way on, never a blank page or endless loading
import { test, expect } from './fixtures.js';
import { API_URL } from './mock-api.js';

const bootError = (page) => page.getByRole('heading', { name: "This page couldn't load" });

test('the main script failing shows a message with a reload link', async ({ page }) => {
  await page.route('**/src/main.jsx*', (r) => r.abort());
  await page.goto('/jobs');
  await expect(bootError(page)).toBeVisible();
  await page.unroute('**/src/main.jsx*');
  await page.getByRole('link', { name: 'Reload page' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Jobs' })).toBeVisible();
  await expect(bootError(page)).toBeHidden();
});

test('a main script that never arrives shows the message after a while', async ({ page }) => {
  await page.clock.install();
  await page.route('**/src/main.jsx*', () => {});
  await page.goto('/jobs', { waitUntil: 'commit' });
  await page.locator('#boot-error').waitFor({ state: 'attached' });
  await expect(bootError(page)).toBeHidden();
  await page.clock.fastForward(21_000);
  await expect(bootError(page)).toBeVisible();
});

test('a font server that never answers does not hold up the page', async ({ page }) => {
  await page.route('https://fonts.googleapis.com/**', () => {});
  await page.goto('/jobs', { waitUntil: 'commit' });
  await expect(page.getByRole('heading', { level: 1, name: 'Jobs' })).toBeVisible();
});

test('one page file failing keeps the menu, and other pages still open', async ({ page }) => {
  await page.route('**/components/Reports.jsx*', (r) => r.abort());
  await page.route(`${API_URL}/api/client-errors`, (r) => r.fulfill({ status: 204 }));
  await page.goto('/jobs');
  await page.getByRole('link', { name: 'Reports' }).first().click();
  await expect(page.getByRole('main').getByRole('heading', { name: "This page couldn't load" })).toBeVisible();
  await page.getByRole('link', { name: 'Jobs' }).first().click();
  await expect(page.getByRole('heading', { level: 1, name: 'Jobs' })).toBeVisible();
});

test('a server that never answers ends the loading state, and Try again works', async ({ page }) => {
  let stuck = true;
  await page.route(`${API_URL}/api/reports/overview*`, (r) => (stuck ? undefined : r.fallback()));
  await page.clock.install();
  const asked = page.waitForRequest(`${API_URL}/api/reports/overview*`);
  await page.goto('/reports');
  await asked;
  await page.clock.fastForward(61_000);
  const main = page.getByRole('main');
  await expect(main.getByText('The server took too long to answer. Try again in a moment.')).toBeVisible();
  stuck = false;
  await main.getByRole('button', { name: 'Try again' }).click();
  await expect(main.getByRole('heading', { name: 'Pain points' })).toBeVisible();
});

test('an unreachable server is reported in plain words', async ({ page }) => {
  await page.route(`${API_URL}/api/reports/overview*`, (r) => r.abort());
  await page.goto('/reports');
  await expect(page.getByRole('main').getByText("Couldn't reach the server. Check your connection and try again.")).toBeVisible();
  await expect(page.getByText('Failed to fetch')).toHaveCount(0);
});
