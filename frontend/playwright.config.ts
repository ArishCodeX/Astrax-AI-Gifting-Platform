import { defineConfig, devices } from '@playwright/test';

// End-to-end tests run against the REAL backend (start it with `python main.py --provider mock`),
// reached through the Vite dev server's proxy. Set ASTRAX_API to point elsewhere.
// CHROME_PATH lets the tests use an installed Chrome instead of Playwright's download.
const executablePath = process.env.CHROME_PATH || undefined;
// ASTRAX_WEB_URL tests an already running build instead (for example the nginx container on :8080).
const webUrl = process.env.ASTRAX_WEB_URL;
// ASTRAX_BROWSERS=all adds Firefox and WebKit (needs `npx playwright install firefox webkit`).
const allBrowsers = process.env.ASTRAX_BROWSERS === 'all';

export default defineConfig({
  testDir: './e2e',
  timeout: 60_000,
  fullyParallel: false,
  workers: 1,
  reporter: [['list']],
  use: {
    baseURL: webUrl ?? 'http://127.0.0.1:5173',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  projects: [
    { name: 'desktop', use: { ...devices['Desktop Chrome'], viewport: { width: 1440, height: 900 }, launchOptions: { executablePath, args: ['--no-sandbox'] } } },
    { name: 'mobile', use: { ...devices['Pixel 7'], viewport: { width: 390, height: 844 }, launchOptions: { executablePath, args: ['--no-sandbox'] } } },
    ...(allBrowsers ? [
      { name: 'firefox', use: { ...devices['Desktop Firefox'], viewport: { width: 1440, height: 900 } } },
      { name: 'webkit', use: { ...devices['Desktop Safari'], viewport: { width: 1440, height: 900 } } },
      { name: 'iphone', use: { ...devices['iPhone 14'] } },
    ] : []),
  ],
  webServer: webUrl ? undefined : {
    command: 'npx vite --host 127.0.0.1 --port 5173 --strictPort',
    url: 'http://127.0.0.1:5173',
    reuseExistingServer: true,
  },
});
