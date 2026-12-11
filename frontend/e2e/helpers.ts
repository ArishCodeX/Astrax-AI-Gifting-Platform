import { expect, type Page } from '@playwright/test';

export const uid = () => Math.random().toString(36).slice(2, 8);

/** Create a fresh buyer through the UI and land on the dashboard. */
export async function signUp(page: Page, company = `Northwind ${uid()}`) {
  const username = `buyer_${uid()}`;
  const password = 'BuyerPass123';
  await page.goto('/signup');
  await page.getByLabel('Username').fill(username);
  await page.getByLabel('Company').fill(company);
  await page.getByLabel('Password').fill(password);
  await page.getByRole('button', { name: 'Create account' }).click();
  await expect(page.getByRole('heading', { name: /requests|first hamper/i })).toBeVisible();
  return { username, password, company };
}
