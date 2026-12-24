// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { test, expect } from '@playwright/test';

// Zero-auth, zero-real-backend smoke checks for public routes and login gates.
test.beforeEach(async ({ page }) => {
  await page.route('**/*', (route) => {
    const url = new URL(route.request().url());
    const isLocal = url.hostname === '127.0.0.1' || url.hostname === 'localhost';
    if (isLocal || url.protocol === 'data:' || url.protocol === 'blob:') {
      return route.continue();
    }
    if (url.hostname === 'codesentinel-1-w52d.onrender.com') {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ status: 'ok', mocked: true }),
      });
    }
    return route.abort();
  });
});

test('landing page (/) renders without fatal errors', async ({ page }) => {
  const errors = [];
  page.on('pageerror', (err) => errors.push(err.message));

  await page.goto('/', { waitUntil: 'domcontentloaded' });
  await expect(page).toHaveTitle(/CodeSentinel/i);

  const iframe = page.locator('iframe[title*="CodeSentinel"]');
  await expect(iframe).toBeVisible();
  expect(errors).toEqual([]);
});

test('terms page (/terms) renders heading and legal sections', async ({ page }) => {
  await page.goto('/terms', { waitUntil: 'domcontentloaded' });

  await expect(page).toHaveTitle(/Terms/i);
  await expect(page.getByRole('heading', { level: 1 })).toContainText(/Terms/i);
  await expect(page.getByRole('navigation', { name: 'Table of contents' })).toBeVisible();
});

test('docs route (/docs) redirects logged-out visitors to login gate', async ({ page }) => {
  await page.goto('/docs', { waitUntil: 'domcontentloaded' });

  await expect(page).toHaveURL(/\/login$/);
  await expect(page.getByRole('heading', { level: 1, name: /Welcome to CodeSentinel/i })).toBeVisible();
  await expect(page.getByRole('button', { name: /Sign in with GitHub/i })).toBeDisabled();
});

test('dashboard route (/dashboard) redirects logged-out visitors to login gate', async ({ page }) => {
  await page.goto('/dashboard', { waitUntil: 'domcontentloaded' });

  await expect(page).toHaveURL(/\/login$/);
  await expect(page.getByRole('heading', { level: 1, name: /Welcome to CodeSentinel/i })).toBeVisible();
  await expect(page.getByRole('button', { name: /Sign in with GitHub/i })).toBeVisible();
});
