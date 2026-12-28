import { test, expect, expectNoHorizontalScroll } from './fixtures.js';

test('a Google connection without Gmail says so and offers to reconnect', async ({ page }) => {
  await page.route('**/api/integrations/me', (route) => route.fulfill({
    json: {
      calendar: [
        { id: 'google', name: 'Google', configured: true, connection: { email: 'sam@example.com', scopes: '', status: 'active', connected_at: '2026-12-01T10:00:00Z', can_send_mail: false } },
        { id: 'microsoft', name: 'Microsoft', configured: true, connection: null },
      ],
      slack: { oauth_configured: false, webhook_allowed: false, connected: false, team: null, channel: null, webhook: false, can_manage: true },
    },
    headers: { 'access-control-allow-origin': '*' },
  }));
  await page.goto('/settings?tab=integrations');
  await expect(page.getByText('Email not allowed. Reconnect and allow Gmail')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Reconnect Google' })).toBeVisible();
  await expect(page.getByText('Work or school accounts only')).toBeVisible();
  await page.setViewportSize({ width: 375, height: 812 });
  await expectNoHorizontalScroll(page);
});
