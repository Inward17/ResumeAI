import { test, expect } from './fixtures.js';

test('create job: required fields, salary check, then save', async ({ page, api }) => {
  await page.goto('/jobs');
  await page.getByRole('button', { name: 'New job' }).first().click();

  const dialog = page.getByRole('dialog', { name: 'New job' });
  await expect(dialog).toBeVisible();
  // Keyboard focus starts in the form, on the title
  await expect(dialog.getByLabel(/Job title/)).toBeFocused();

  const create = page.getByRole('button', { name: 'Create job' });
  await expect(create).toBeDisabled();

  await dialog.getByLabel(/Job title/).fill('Data Analyst');
  await expect(create).toBeDisabled(); // description still missing
  await dialog.getByLabel(/Job description/).fill('Builds dashboards from SQL.');
  await expect(create).toBeEnabled();

  await dialog.getByLabel(/Salary min/).fill('90000');
  await dialog.getByLabel(/Salary max/).fill('50000');
  await expect(dialog.getByText('Lower than the minimum.')).toBeVisible();
  await expect(create).toBeDisabled();
  await dialog.getByLabel(/Salary max/).fill('120000');

  const skills = dialog.getByLabel('Required skills');
  await skills.fill('SQL');
  await skills.press('Enter');
  await expect(dialog.getByRole('button', { name: 'Remove SQL' })).toBeVisible();

  await create.click();
  await expect(dialog).toBeHidden();

  const post = api.calls.find((c) => c.method === 'POST' && c.path === '/api/jobs');
  expect(post.body).toMatchObject({
    job_title: 'Data Analyst', job_description: 'Builds dashboards from SQL.', required_skills: ['SQL'],
    salary_min: 90000, salary_max: 120000, status: 'Active',
  });
  await expect(page.getByText('Data Analyst').first()).toBeVisible();
});

test('Escape closes the job modal and returns focus to the button that opened it', async ({ page }) => {
  await page.goto('/jobs');
  const open = page.getByRole('button', { name: 'New job' }).first();
  await open.click();
  const dialog = page.getByRole('dialog', { name: 'New job' });
  await expect(dialog).toBeVisible();

  // Focus stays trapped inside the dialog
  for (let i = 0; i < 25; i += 1) await page.keyboard.press('Tab');
  expect(await dialog.evaluate((el) => el.contains(document.activeElement))).toBe(true);

  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(open).toBeFocused();
});
