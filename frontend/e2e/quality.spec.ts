import { test, expect } from '@playwright/test';
import { signUp } from './helpers';

// Nothing should scroll sideways on any main screen, at any viewport in the project matrix.
test('no horizontal overflow on the main buyer screens', async ({ page }) => {
  await signUp(page);
  const check = async (where: string) => {
    const over = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(over, `${where} overflows by ${over}px`).toBeLessThanOrEqual(1);
  };
  await check('dashboard');
  await page.goto('/new'); await check('brief');
  await page.locator('#occasion').fill('Diwali');
  await page.locator('#people').fill('120');
  await page.locator('#budget').fill('1200');
  await page.getByRole('button', { name: 'Pack my hamper' }).click();
  await expect(page.locator('.box-item').first()).toBeVisible();
  await check('composer');
  await page.getByRole('link', { name: 'Review and approve' }).click();
  await expect(page.getByRole('heading', { name: 'Review your order' })).toBeVisible();
  await check('review');
  await page.goto(page.url().replace(/review$/, 'impact'));
  await expect(page.locator('.impact-num')).toBeVisible();
  await check('impact report');
});

test('the item drawer works from the keyboard and returns focus', async ({ page, isMobile }) => {
  test.skip(isMobile, 'keyboard flow is a desktop concern');
  await signUp(page);
  await page.goto('/new');
  await page.locator('#occasion').fill('Diwali');
  await page.locator('#people').fill('50');
  await page.locator('#budget').fill('1500');
  await page.keyboard.press('Enter');
  const first = page.locator('.box-item').first();
  await expect(first).toBeVisible();
  await first.focus();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('dialog')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Close' })).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(page.getByRole('dialog')).toBeHidden();
  await expect(first).toBeFocused();
});
