import { test, expect, type Page } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';
import { signUp } from './helpers';

const ADMIN_PASSWORD = process.env.ASTRAX_ADMIN_PASSWORD ?? 'AdminPass123';

// WCAG 2.1 A and AA rules from axe-core. Any violation fails, with the rule and the elements listed.
async function audit(page: Page, where: string) {
  const r = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']).analyze();
  const summary = r.violations.map((v) => `${v.id} (${v.impact}): ${v.nodes.slice(0, 3).map((n) => n.target.join(' ')).join(' | ')}`);
  expect(summary, `${where} has accessibility violations`).toEqual([]);
}

test('buyer screens pass an automated WCAG AA audit', async ({ page }) => {
  await page.goto('/login'); await audit(page, 'login');
  await page.goto('/signup'); await audit(page, 'signup');
  await signUp(page);
  await audit(page, 'empty dashboard');
  await page.goto('/new'); await audit(page, 'brief');
  await page.locator('#occasion').fill('Diwali');
  await page.locator('#people').fill('120');
  await page.locator('#budget').fill('1500');
  await page.getByRole('button', { name: 'Pack my hamper' }).click();
  await expect(page.locator('.box-item').first()).toBeVisible();
  await audit(page, 'composer');
  await page.locator('.box-item').first().click();
  await expect(page.getByRole('dialog')).toBeVisible();
  await audit(page, 'item drawer');
  await page.keyboard.press('Escape');
  const url = page.url();
  await page.goto(url + '/review'); await expect(page.getByRole('heading', { name: 'Review your order' })).toBeVisible();
  await audit(page, 'review');
  await page.goto(url + '/impact'); await expect(page.locator('.impact-num')).toBeVisible();
  await audit(page, 'impact report');
  await page.goto('/'); await expect(page.locator('.label-card').first()).toBeVisible();
  await audit(page, 'dashboard');
});

test('admin screens pass an automated WCAG AA audit', async ({ page }) => {
  await page.goto('/login');
  await page.getByLabel('Username').fill('admin');
  await page.getByLabel('Password').fill(ADMIN_PASSWORD);
  await page.getByRole('button', { name: 'Log in' }).click();
  await expect(page).toHaveURL(/\/$/);
  await page.goto('/admin'); await expect(page.getByRole('tablist')).toBeVisible();
  await audit(page, 'queue');
  await page.goto('/admin/ledger'); await expect(page.getByRole('button', { name: 'Verify the ledger' })).toBeVisible();
  await audit(page, 'ledger');
  await page.goto('/admin/users'); await expect(page.getByRole('button', { name: 'Add person' })).toBeVisible();
  await audit(page, 'people');
  await page.goto('/admin/system'); await expect(page.getByText(/Everything is running|The API reports/)).toBeVisible();
  await expect(page.locator('.sys-table').first()).toBeVisible();
  await audit(page, 'system');
  const over = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(over, `system page overflows by ${over}px`).toBeLessThanOrEqual(1);
});
