// End-to-end tests: the Vite dev server with the sign-in bypass, and the backend API
// mocked in the browser (e2e/mock-api.js), so no MongoDB, Firebase or AI keys are needed.
import { defineConfig, devices } from '@playwright/test';
import { API_URL } from './e2e/mock-api.js';

const PORT = 3100;

export default defineConfig({
  testDir: './e2e',
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [['list'], ['html', { open: 'never' }]] : 'list',
  use: {
    baseURL: `http://localhost:${PORT}`,
    trace: 'retain-on-failure',
    reducedMotion: 'reduce',
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: {
    command: `yarn vite --port ${PORT} --strictPort`,
    url: `http://localhost:${PORT}`,
    reuseExistingServer: !process.env.CI,
    timeout: 120_000,
    // Real env vars win over frontend/.env, so a developer's own .env doesn't leak into tests.
    // The Firebase values are placeholders: the bypass user never calls Firebase.
    env: {
      VITE_AUTH_DISABLED: 'true',
      VITE_API_URL: API_URL,
      VITE_BASE_PATH: '/',
      VITE_FIREBASE_API_KEY: 'e2e-placeholder',
      VITE_FIREBASE_AUTH_DOMAIN: 'e2e.example.com',
      VITE_FIREBASE_PROJECT_ID: 'e2e-placeholder',
      VITE_FIREBASE_STORAGE_BUCKET: '',
      VITE_FIREBASE_MESSAGING_SENDER_ID: '',
      VITE_FIREBASE_APP_ID: 'e2e-placeholder',
      VITE_FIREBASE_MEASUREMENT_ID: '',
    },
  },
});
