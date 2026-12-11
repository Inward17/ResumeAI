import { test, expect, mockApi } from './fixtures.js';

test('logging out in one tab logs out another tab with the same account', async ({ page, context }) => {
  await page.goto('/dashboard');
  await expect(page.getByRole('heading', { name: 'Overview' })).toBeVisible();

  const tab2 = await context.newPage();
  const tab2Api = await mockApi(tab2);
  await tab2.goto('/dashboard');
  await expect(tab2.getByRole('heading', { name: 'Overview' })).toBeVisible();

  await page.getByRole('button', { name: 'Log out' }).click();

  await expect(page).toHaveURL(/\/login$/);
  await expect(tab2).toHaveURL(/\/login$/);
  expect(tab2Api.unhandled).toEqual([]);
  await tab2.close();
});

test('logging out in one tab ignores another tab with a different session account', async ({ page, context }) => {
  await page.addInitScript(() => sessionStorage.setItem('resumeai.e2e_uid', 'user-a'));
  await page.goto('/dashboard');
  await expect(page.getByRole('heading', { name: 'Overview' })).toBeVisible();

  const tab2 = await context.newPage();
  await tab2.addInitScript(() => sessionStorage.setItem('resumeai.e2e_uid', 'user-b'));
  const tab2Api = await mockApi(tab2);
  await tab2.goto('/dashboard');
  await expect(tab2.getByRole('heading', { name: 'Overview' })).toBeVisible();

  await page.getByRole('button', { name: 'Log out' }).click();

  await expect(page).toHaveURL(/\/login$/);
  await expect(tab2).toHaveURL(/\/dashboard$/);
  await expect(tab2.getByRole('heading', { name: 'Overview' })).toBeVisible();
  expect(tab2Api.unhandled).toEqual([]);
  await tab2.close();
});
