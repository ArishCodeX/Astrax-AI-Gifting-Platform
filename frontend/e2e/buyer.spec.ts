import { test, expect, type Page } from '@playwright/test';
import { signUp } from './helpers';

async function brief(page: Page, occasion: string, people: string, budget: string, prefs: string[] = []) {
  await page.getByRole('link', { name: /start a hamper/i }).first().click();
  await page.locator('#occasion').fill(occasion);
  await page.locator('#people').fill(people);
  await page.locator('#budget').fill(budget);
  for (const p of prefs) await page.getByRole('button', { name: p, exact: true }).click();
  await page.getByRole('button', { name: 'Pack my hamper' }).click();
  await expect(page).toHaveURL(/\/requests\/gr_[0-9a-f]+$/);
}

test('brief validates in plain words', async ({ page }) => {
  await signUp(page);
  await page.getByRole('link', { name: /start a hamper/i }).first().click();
  await page.getByRole('button', { name: 'Pack my hamper' }).click();
  await expect(page.getByText('Name the occasion')).toBeVisible();
  await expect(page.getByText('Enter how many people')).toBeVisible();
  await expect(page.getByText('Enter a budget per hamper')).toBeVisible();
});

test('pack, swap, ask for changes, review and approve', async ({ page }) => {
  await signUp(page);
  await expect(page.getByText('Nothing packed yet')).toBeVisible();
  await brief(page, 'Diwali', '120', '2000', ['Plastic-free']);

  // The packing table
  await expect(page.getByRole('heading', { name: 'Diwali, for 120 people' })).toBeVisible();
  const items = page.locator('.box-item');
  await expect(items.first()).toBeVisible();
  const before = await items.count();
  expect(before).toBeGreaterThan(0);
  await expect(page.getByText('Estimated total')).toBeVisible();

  // Item drawer and a swap within budget
  await items.first().click();   // the priciest item: cheaper swaps fit the budget
  const drawer = page.getByRole('dialog');
  await expect(drawer.getByText("Why it's in the box")).toBeVisible();
  const swapBtn = drawer.getByRole('button', { name: /^Swap in / }).first();
  await expect(swapBtn).toBeVisible();
  const swappedName = (await swapBtn.getAttribute('aria-label'))!.replace('Swap in ', '');
  await swapBtn.click();
  await expect(page.getByRole('status').getByText(`Swapped in ${swappedName}`)).toBeVisible();
  await expect(drawer).toBeHidden();
  await expect(page.locator('.box-name', { hasText: swappedName })).toBeVisible();
  await expect(page.getByText(/^Version 2/)).toBeVisible();

  // Earlier versions are viewable but read-only
  await page.getByRole('button', { name: /^Version 1/ }).click();
  await expect(page.getByText("You're looking at version 1")).toBeVisible();
  await page.getByRole('button', { name: 'Back to the current version' }).click();

  // Ask for changes in words
  await page.getByRole('textbox', { name: 'Ask for changes' }).fill('Make it cheaper, around 1500');
  await page.getByRole('button', { name: 'Send' }).click();
  await expect(page.locator('.msg-client').last()).toContainText('Make it cheaper');
  await expect(page.locator('.msg-ai').last()).toBeVisible();

  // Review and approve
  await page.getByRole('link', { name: 'Review and approve' }).click();
  await expect(page.getByRole('heading', { name: 'Review your order' })).toBeVisible();
  const approve = page.getByRole('button', { name: 'Approve order' });
  await expect(approve).toBeDisabled();
  await page.getByRole('checkbox').check();
  await approve.click();
  await expect(page.getByRole('heading', { name: 'Order approved' })).toBeVisible();
  await expect(page.getByText(/Ledger block/)).toBeVisible();

  // Impact report for the CSR file, sealed as approved with the ledger block
  await page.getByRole('link', { name: /impact report/i }).click();
  await expect(page.getByRole('heading', { name: /, Diwali$/ })).toBeVisible();
  await expect(page.getByText('Approved order')).toBeVisible();
  await expect(page.locator('.impact-num')).toHaveText(/\d/);
  await expect(page.getByText(/Approval recorded in the Astrax ledger, block #\d+/)).toBeVisible();
  await expect(page.locator('.impact-table tbody tr').first()).toBeVisible();

  // Dashboard reflects it
  await page.goto('/');
  await expect(page.locator('.label-card').first()).toContainText('Approved');
});

test('a swap that breaks a rule is refused with the reason', async ({ page }) => {
  await signUp(page);
  await brief(page, 'New Year', '20', '900');
  await page.locator('.box-item').first().click();
  const drawer = page.getByRole('dialog');
  await drawer.getByLabel('Include over budget').check();
  const over = drawer.locator('li', { hasText: 'over budget' }).getByRole('button', { name: /^Swap in/ }).first();
  await over.click();
  await expect(drawer.getByText("That swap wasn't made")).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(drawer).toBeHidden();
});

test('an impossible brief goes to the gifting team', async ({ page }) => {
  await signUp(page);
  await brief(page, 'Onam', '50', '150', ['Locally made', 'Handmade']);
  await expect(page.getByRole('heading', { name: /gifting team is packing this one/ })).toBeVisible();
  await expect(page.getByText('With our team').first()).toBeVisible();
});

test('cancel a request', async ({ page }) => {
  await signUp(page);
  await brief(page, 'Holi', '10', '1000');
  await page.getByRole('button', { name: 'Cancel this request' }).click();
  await page.getByRole('button', { name: 'Cancel request' }).click();
  await expect(page.getByText('This request was cancelled')).toBeVisible();
});

// Backend behaviours found while building (reported to the team): the frontend must catch them.
test('a hamper priced for the wrong headcount is flagged, fixed, and blocked from approval until then', async ({ page }) => {
  await signUp(page);
  await brief(page, 'Holi', '120', '1200');
  const warn = page.getByRole('alert').filter({ hasText: 'This hamper was priced for' });
  await expect(warn).toBeVisible();
  await page.getByRole('link', { name: 'Review and approve' }).click();
  await page.getByRole('checkbox').check();
  await expect(page.getByRole('button', { name: 'Approve order' })).toBeDisabled();
  await page.getByRole('link', { name: 'Fix the quantity' }).click();
  await page.getByRole('button', { name: 'Price it for 120' }).click();
  await expect(warn).toBeHidden();
  await expect(page.locator('.slip-row').first()).toContainText('× 120 hampers');
});

test('a brief answered without a hamper can be packed from the page', async ({ page }) => {
  await signUp(page);
  await brief(page, 'New Year', '40', '2500', ['Eco-friendly']);   // untick the default: no preferences
  await expect(page.getByRole('heading', { name: "The hamper isn't packed yet" })).toBeVisible();
  await page.getByRole('button', { name: 'Pack the hamper' }).click();
  await expect(page.locator('.box-item').first()).toBeVisible();
});
