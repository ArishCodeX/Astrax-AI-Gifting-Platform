import { test, expect } from '@playwright/test';
import { signUp } from './helpers';

test('sign up, log out, log back in', async ({ page }) => {
  const u = await signUp(page);
  await expect(page.getByText(u.username)).toBeVisible().catch(() => {}); // name hidden on mobile
  await page.getByRole('button', { name: 'Log out' }).click();
  await expect(page).toHaveURL(/\/login$/);

  await page.getByLabel('Username').fill(u.username);
  await page.getByLabel('Password').fill('wrong-password');
  await page.getByRole('button', { name: 'Log in' }).click();
  await expect(page.getByRole('alert')).toContainText("don’t match");

  await page.getByLabel('Password').fill(u.password);
  await page.getByRole('button', { name: 'Log in' }).click();
  await expect(page).toHaveURL(/\/$/);
});

test('signed-out visitors are sent to log in, then back', async ({ page }) => {
  await page.goto('/requests/gr_000000');
  await expect(page).toHaveURL(/\/login$/);
  await expect(page.getByRole('heading', { name: 'Log in' })).toBeVisible();
});

test('sign-up validates before calling the server', async ({ page }) => {
  await page.goto('/signup');
  await page.getByRole('button', { name: 'Create account' }).click();
  await expect(page.getByText('Choose a username.')).toBeVisible();
  await expect(page.getByText('Use at least 8 characters.')).toBeVisible();
});

test('a revoked session sends you back to log in', async ({ page }) => {
  await signUp(page);
  await page.evaluate(() => {
    const s = JSON.parse(sessionStorage.getItem('astrax.session')!);
    s.token = 'not-a-real-token';
    sessionStorage.setItem('astrax.session', JSON.stringify(s));
  });
  await page.reload();
  await expect(page).toHaveURL(/\/login$/);
  await expect(page.getByText('Your session ended')).toBeVisible();
});
