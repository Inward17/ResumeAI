import { readFile } from 'node:fs/promises';
import { test, expect, mockApi, expectNoHorizontalScroll } from './fixtures.js';

const roleMatch = (page) => page.getByRole('group', { name: 'Role match' });
const load = (page, xml) => page.getByLabel('Scoring XML file').setInputFiles({ name: 's.xml', mimeType: 'text/xml', buffer: Buffer.from(xml) });
const file = (inner) => `<hirecert-config version="1">${inner}</hirecert-config>`;

test('weights are saved only when they add up, then a job can be re-scored', async ({ page, api }) => {
  await page.goto('/settings?tab=scoring');
  const save = page.getByRole('button', { name: 'Save' });
  await expect(save).toBeDisabled();
  await roleMatch(page).getByLabel('GitHub code').fill('10');
  await expect(page.getByText('Total 75% — add 25')).toBeVisible();
  await expect(save).toBeDisabled();
  await roleMatch(page).getByLabel('Work experience').fill('55');
  await save.click();
  await expect(page.getByText('Jobs on other scoring')).toBeVisible();
  expect(api.calls.find((c) => c.method === 'PUT' && c.path === '/api/org/scoring').body.role_match)
    .toEqual({ github: 10, experience: 55, projects: 25, skills: 10 });

  await page.getByRole('button', { name: 'Re-score Backend Engineer' }).click();
  await expect(page.getByRole('alertdialog')).toContainText('12 candidates will get new scores');
  await page.getByRole('alertdialog').getByRole('button', { name: 'Re-score' }).click();
  await expect(page.getByText('12 candidates in Backend Engineer.', { exact: true })).toBeVisible();
  await expect(page.getByText('Jobs on other scoring')).toHaveCount(0);
  expect(api.calls.filter((c) => c.path.endsWith('/rescore')).map((c) => c.query)).toEqual(['', '?after=a10']);
});

test('the XML file can be downloaded, edited and loaded back', async ({ page, api }) => {
  await page.goto('/settings?tab=scoring');
  const [download] = await Promise.all([page.waitForEvent('download'), page.getByRole('button', { name: 'Download XML' }).click()]);
  const xml = await readFile(await download.path(), 'utf8');
  expect(xml).toContain('<role-match github="35" experience="30" projects="25" skills="10"/>');
  await load(page, xml.replace('github="35" experience="30"', 'github="0" experience="65"').replace('  <scoring>', '  <pipeline/>\n  <scoring>'));
  await expect(page.getByText('Not used: pipeline.', { exact: false }).first()).toBeVisible();
  await expect(roleMatch(page).getByLabel('Work experience')).toHaveValue('65');
  expect(api.calls.some((c) => c.method === 'PUT')).toBe(false); // loading never saves
});

for (const [name, xml, message] of [
  ['bad total', file('<scoring><role-match github="50" experience="60" projects="0" skills="0"/></scoring>'), 'adds up to 110, not 100'],
  ['missing value', file('<scoring><credibility github="50" web="50"/></scoring>'), 'missing "linkedin"'],
  ['fraction', file('<scoring><credibility github="0.5" linkedin="50" web="50"/></scoring>'), 'whole number'],
  ['unknown value', file('<scoring><credibility github="50" linkedin="20" web="30" photo="0"/></scoring>'), '"photo"'],
  ['broken XML', '<hirecert-config version="1"><scoring>', 'not valid XML'],
  ['entity', `<!DOCTYPE x [<!ENTITY a "1">]>${file('<scoring/>')}`, 'DOCTYPE'],
  ['other file', '<rss/>', 'not a HireCert file'],
  ['no scoring', file(''), 'one <scoring> section'],
]) {
  test(`a file with a problem changes nothing: ${name}`, async ({ page }) => {
    await page.goto('/settings?tab=scoring');
    await load(page, xml);
    await expect(page.getByText(message, { exact: false }).first()).toBeVisible();
    await expect(roleMatch(page).getByLabel('GitHub code')).toHaveValue('35');
  });
}

test('members can look but not change, and it fits a phone', async ({ page }) => {
  await mockApi(page, { scoring: { can_manage: false } });
  await page.setViewportSize({ width: 375, height: 812 });
  await page.goto('/settings?tab=scoring');
  await expect(roleMatch(page).getByLabel('GitHub code')).toBeDisabled();
  await expect(page.getByText('Only owners and admins can change this.')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Load XML', exact: true })).toHaveCount(0);
  await expectNoHorizontalScroll(page);
});
