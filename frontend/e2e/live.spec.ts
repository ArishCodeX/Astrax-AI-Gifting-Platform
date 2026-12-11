import { test, expect } from '@playwright/test';
import { signUp } from './helpers';

const ADMIN_PASSWORD = process.env.ASTRAX_ADMIN_PASSWORD ?? 'AdminPass123';

// Poll fast in tests; the app reads this override from localStorage.
test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('astrax.pollMs', '1000'));
});

test('buyer sees a team reply arrive and the admin queue picks up a new ticket, without reloading', async ({ page, browser, request }) => {
  // Admin opens the queue first, in a separate browser
  const adminCtx = await browser.newContext();
  const admin = await adminCtx.newPage();
  await admin.addInitScript(() => localStorage.setItem('astrax.pollMs', '1000'));
  await admin.goto('/login');
  await admin.getByLabel('Username').fill('admin');
  await admin.getByLabel('Password').fill(ADMIN_PASSWORD);
  await admin.getByRole('button', { name: 'Log in' }).click();
  await expect(admin).toHaveURL(/\/$/);
  await admin.getByRole('link', { name: 'Admin console' }).click();
  await expect(admin.getByText(/Updated just now/)).toBeVisible();

  // Buyer raises a brief the AI hands to the team
  await signUp(page);
  await page.getByRole('link', { name: /start a hamper/i }).first().click();
  await page.locator('#occasion').fill('Diwali');
  await page.locator('#people').fill('500');
  await page.locator('#budget').fill('150');
  await page.getByRole('button', { name: 'Locally made', exact: true }).click();
  await page.getByRole('button', { name: 'Handmade', exact: true }).click();
  await page.getByRole('button', { name: 'Pack my hamper' }).click();
  await expect(page.getByRole('heading', { name: /gifting team is packing this one/ })).toBeVisible();
  const ref = (await page.getByText(/Reference HSI-/).textContent())!.match(/HSI-[0-9a-f]{8}/)![0];

  // The admin's open queue shows it as new
  await expect(admin.locator(`a[href="/admin/tickets/${ref}"]`)).toBeVisible({ timeout: 10000 });
  await expect(admin.getByText(/\d+ new since you opened this/)).toBeVisible();
  await adminCtx.close();

  // The team answers through the API while the buyer's page stays open
  const login = await request.post('/v1/auth/login', { data: { username: 'admin', password: ADMIN_PASSWORD } });
  const { access_token } = await login.json();
  const res = await request.post('/v1/human_si/resolve', {
    headers: { Authorization: `Bearer ${access_token}` },
    data: { ticket_id: ref, answer: 'Nothing local and handmade fits ₹150. Can we stretch to ₹200?' },
  });
  expect(res.ok()).toBeTruthy();

  await expect(page.getByRole('heading', { name: 'Our gifting team replied' })).toBeVisible({ timeout: 10000 });
  await expect(page.getByText('Can we stretch to ₹200?')).toBeVisible();
  await expect(page.getByRole('status').filter({ hasText: 'Our gifting team replied.' })).toBeVisible();
});
