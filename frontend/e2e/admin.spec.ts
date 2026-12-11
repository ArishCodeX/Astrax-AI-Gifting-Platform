import { test, expect, type Page } from '@playwright/test';
import { signUp, uid } from './helpers';

// The backend creates "admin" on first start from EDGE_SI_ADMIN_PASSWORD.
const ADMIN_PASSWORD = process.env.ASTRAX_ADMIN_PASSWORD ?? 'AdminPass123';

async function logIn(page: Page, username: string, password: string) {
  await page.goto('/login');
  await page.getByLabel('Username').fill(username);
  await page.getByLabel('Password').fill(password);
  await page.getByRole('button', { name: 'Log in' }).click();
  await expect(page).toHaveURL(/\/$/);
}
async function logOut(page: Page) {
  await page.getByRole('button', { name: 'Log out' }).click();
  await expect(page).toHaveURL(/\/login$/);
}

test('escalate, pack by hand, second approval by another admin, buyer sees the reply', async ({ page }) => {
  // Buyer raises something the AI can't pack
  const buyer = await signUp(page);
  await page.getByRole('link', { name: /start a hamper/i }).first().click();
  await page.locator('#occasion').fill('Diwali');
  await page.locator('#people').fill('500');
  await page.locator('#budget').fill('150');
  await page.getByRole('button', { name: 'Locally made', exact: true }).click();
  await page.getByRole('button', { name: 'Handmade', exact: true }).click();
  await page.getByRole('button', { name: 'Pack my hamper' }).click();
  await expect(page.getByRole('heading', { name: /gifting team is packing this one/ })).toBeVisible();
  const ref = (await page.getByText(/Reference HSI-/).textContent())!.match(/HSI-[0-9a-f]{8}/)![0];
  await logOut(page);

  // First admin packs it by hand; over-budget warning needs an explicit override
  await logIn(page, 'admin', ADMIN_PASSWORD);
  await page.getByRole('link', { name: 'Admin console' }).click();
  await page.locator(`a[href="/admin/tickets/${ref}"]`).click();
  await expect(page.getByRole('heading', { name: `Diwali for 500, ${buyer.company}` })).toBeVisible();
  await page.getByLabel('Search the catalogue').fill('coconut');
  await page.getByRole('button', { name: /^Add Cold-pressed coconut oil soap/ }).click();
  await page.getByLabel('Answer to the buyer').fill('Nothing handmade and local fits ₹150, so we packed a ₹160 soap.');
  await page.getByRole('button', { name: 'Send to buyer' }).click();
  await expect(page.getByText('Not sent')).toBeVisible();
  await page.getByText("Send anyway: I'm overriding these warnings").click();
  await page.getByRole('button', { name: 'Send to buyer' }).click();
  await expect(page.getByRole('heading', { name: /Second approval/ })).toBeVisible();
  await expect(page.getByText('You proposed this')).toBeVisible();

  // Add a second admin
  const second = `ops_${uid()}`;
  await page.getByRole('link', { name: 'People' }).click();
  await page.getByLabel('Username').fill(second);
  await page.getByLabel('Temporary password').fill('SecondAdmin123');
  await page.getByText('Admin: sees every company').click();
  await page.getByRole('button', { name: 'Add person' }).click();
  await expect(page.getByRole('cell', { name: second })).toBeVisible();
  await logOut(page);

  // Second admin approves
  await logIn(page, second, 'SecondAdmin123');
  await page.goto(`/admin/tickets/${ref}`);
  await page.getByLabel('Note for the ledger').fill('Checked the override.');
  await page.getByRole('button', { name: 'Approve and send' }).click();
  await expect(page.getByRole('heading', { name: /Resolved by admin, approved by/ })).toBeVisible();
  await logOut(page);

  // Buyer sees the reply
  await logIn(page, buyer.username, buyer.password);
  await page.locator('.label-card').first().click();
  await expect(page.getByRole('heading', { name: 'Our gifting team replied' })).toBeVisible();
  await expect(page.getByText('we packed a ₹160 soap')).toBeVisible();
});

test('ledger verifies and buyers cannot open the admin console', async ({ page }) => {
  await logIn(page, 'admin', ADMIN_PASSWORD);
  await page.goto('/admin/ledger');
  await page.getByRole('button', { name: 'Verify the ledger' }).click();
  await expect(page.getByText(/Chain intact, \d+ blocks/)).toBeVisible();
  await expect(page.locator('table.blocks tbody tr').first()).toBeVisible();
  await logOut(page);

  await signUp(page);
  await expect(page.getByRole('link', { name: 'Admin console' })).toHaveCount(0);
  await page.goto('/admin');
  await expect(page).toHaveURL(/\/$/);
});
