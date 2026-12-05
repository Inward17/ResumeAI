import { test as base, expect } from '@playwright/test';
import { mockApi } from './mock-api.js';

/**
 * `api` is the default fake backend, installed before the test navigates. For other data,
 * call `mockApi(page, overrides)` in the test: routes added later take precedence.
 * Every test fails on an uncaught page error.
 */
export const test = base.extend({
  // auto: every test gets the fake backend, even one that never reads `api`
  api: [async ({ page }, use) => {
    const errors = [];
    page.on('pageerror', (err) => errors.push(err.message));
    const api = await mockApi(page);
    await use(api);
    expect(errors, 'uncaught errors in the page').toEqual([]);
    expect(api.unhandled, 'API requests with no mock').toEqual([]);
  }, { auto: true }],
});

export { expect, mockApi };

/** The page must not scroll sideways (checked at phone width) */
export const expectNoHorizontalScroll = async (page) => {
  const overflow = await page.evaluate(() => {
    const doc = document.documentElement;
    const scrollers = [doc, document.querySelector('main')].filter(Boolean);
    return Math.max(...scrollers.map((el) => el.scrollWidth - el.clientWidth));
  });
  expect(overflow, 'horizontal overflow in px').toBeLessThanOrEqual(0);
};
