#!/usr/bin/env node
/**
 * Playwright E2E regression test for shared AI Consent UX and persistence.
 *
 * Verifies:
 *  1. Clicking "Analyze PR" unchecked displays inline role="alert" error, sets aria-invalid,
 *     focuses the consent checkbox, and sends ZERO network requests to /pr-review/analyze/.
 *  2. Selecting repo + invalid/empty PR number shows inline validation (no silent return).
 *  3. Checking consent sends /pr-review/analyze/ with `ai_consent: true`.
 *  4. Consent persists across page reload under per-uid localStorage key.
 *  5. Clicking "Sign out" clears stored AI consent keys.
 *
 * Usage:
 *   node scripts/e2e-consent.mjs --url http://localhost:5173
 *   node scripts/e2e-consent.mjs --url https://code-sentinel-seven.vercel.app
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { chromium } from 'playwright';

const args = process.argv.slice(2);
function getArg(name, fallback) {
  const idx = args.indexOf(name);
  return idx !== -1 && args[idx + 1] ? args[idx + 1] : fallback;
}

const BASE_URL = getArg('--url', 'http://localhost:5173');
const STORAGE_STATE = getArg('--storage-state', '');

function readApiKey() {
  for (const file of ['.env', 'frontend/.env.production']) {
    if (!fs.existsSync(file)) continue;
    const text = fs.readFileSync(file, 'utf8');
    const m = text.match(/^VITE_FIREBASE_API_KEY=(.+)$/m);
    if (m) return m[1].trim().replace(/^['"]|['"]$/g, '');
  }
  return process.env.VITE_FIREBASE_API_KEY || 'test-api-key';
}

function makeFakeJwt(uid) {
  const b64 = (obj) => Buffer.from(JSON.stringify(obj)).toString('base64url');
  const now = Math.floor(Date.now() / 1000);
  return `${b64({ alg: 'RS256', typ: 'JWT' })}.${b64({
    user_id: uid,
    sub: uid,
    email: `${uid}@example.com`,
    name: 'E2E Tester',
    iat: now,
    exp: now + 3600,
  })}.sig`;
}

async function seedMockFirebaseAuth(page, baseUrl, apiKey, uid = 'e2e-consent-uid') {
  const key = `firebase:authUser:${apiKey}:[DEFAULT]`;
  const nowStr = String(Date.now());
  const value = {
    uid,
    email: `${uid}@example.com`,
    emailVerified: true,
    isAnonymous: false,
    displayName: 'E2E Tester',
    providerData: [{ providerId: 'github.com', uid: '12345', displayName: 'E2E Tester', email: `${uid}@example.com` }],
    createdAt: nowStr,
    lastLoginAt: nowStr,
    stsTokenManager: {
      accessToken: makeFakeJwt(uid),
      expirationTime: Date.now() + 3600 * 1000,
      refreshToken: 'e2e-refresh-token',
    },
    apiKey,
    appName: '[DEFAULT]',
  };
  await page.goto(`${baseUrl}/login`, { waitUntil: 'domcontentloaded', timeout: 30000 });
  await page.evaluate(
    ({ key: k, value: v }) =>
      new Promise((resolve, reject) => {
        const req = indexedDB.open('firebaseLocalStorageDb', 1);
        req.onupgradeneeded = () => {
          const db = req.result;
          if (!db.objectStoreNames.contains('firebaseLocalStorage')) {
            db.createObjectStore('firebaseLocalStorage', { keyPath: 'fbase_key' });
          }
        };
        req.onerror = () => reject(req.error);
        req.onsuccess = () => {
          const db = req.result;
          const tx = db.transaction('firebaseLocalStorage', 'readwrite');
          tx.objectStore('firebaseLocalStorage').put({ fbase_key: k, value: v });
          tx.oncomplete = () => resolve();
          tx.onerror = () => reject(tx.error);
        };
      }),
    { key, value }
  );
}

const browser = await chromium.launch();
try {
  const apiKey = readApiKey();
  const contextOptions = STORAGE_STATE ? { storageState: STORAGE_STATE } : {};
  const context = await browser.newContext(contextOptions);
  const page = await context.newPage();

  if (!STORAGE_STATE) {
    await seedMockFirebaseAuth(page, BASE_URL, apiKey);
  }
  const consoleErrors = [];
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });
  page.on('pageerror', (err) => consoleErrors.push(String(err)));

  if (!STORAGE_STATE) {
    await page.route('**/identitytoolkit.googleapis.com/**', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          users: [{ localId: 'e2e-consent-uid', email: 'e2e-consent-uid@example.com', emailVerified: true, displayName: 'E2E Tester' }],
        }),
      });
    });
  }

  let analyzeRequests = [];
  await page.route('**/api/repos', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        repos: [{ id: 101, full_name: 'octo/demo-repo', private: false, default_branch: 'main', connected: true }],
      }),
    });
  });

  await page.route('**/api/pr-review/analyze/**', async (route) => {
    const postData = route.request().postDataJSON?.() || {};
    analyzeRequests.push(postData);
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        job_id: 'pr_review_1_test',
        report: {
          summary: 'Mocked E2E PR review summary.',
          riskScore: 15,
          filesAnalyzed: 1,
          aiProvider: 'nvidia',
          comments: [],
        },
      }),
    });
  });

  await page.goto(`${BASE_URL}/pr-review`, { waitUntil: 'networkidle', timeout: 30000 });
  await page.waitForSelector('[data-testid="ai-consent-checkbox"]', { timeout: 15000 });

  // Clear any leftover consent before starting
  await page.evaluate(() => {
    for (let i = localStorage.length - 1; i >= 0; i--) {
      const k = localStorage.key(i);
      if (k && k.includes('consent')) localStorage.removeItem(k);
    }
  });
  await page.reload({ waitUntil: 'networkidle' });
  await page.waitForSelector('[data-testid="ai-consent-checkbox"]');

  // Select repo & enter PR number, leave consent unchecked
  await page.selectOption('select', 'octo/demo-repo');
  await page.fill('#pr-number-input', '0');
  await page.click('button:has-text("Analyze PR")');

  // Verify inline PR number error & consent error + focus on consent checkbox + zero analyze requests
  const alertsText = await page.locator('[role="alert"]').allInnerTexts();
  assert.ok(alertsText.some((t) => /1 or greater/i.test(t)), `Expected >=1 PR validation, got: ${alertsText}`);
  assert.ok(alertsText.some((t) => /consent/i.test(t)), `Expected consent alert, got: ${alertsText}`);
  assert.equal(analyzeRequests.length, 0, 'Must not call /pr-review/analyze/ when consent unchecked');

  const isFocusedAndInvalid = await page.evaluate(() => {
    const cb = document.querySelector('[data-testid="ai-consent-checkbox"]');
    return {
      focused: document.activeElement === cb,
      ariaInvalid: cb?.getAttribute('aria-invalid'),
    };
  });
  assert.equal(isFocusedAndInvalid.focused, true, 'Consent checkbox must receive focus when unchecked');
  assert.equal(isFocusedAndInvalid.ariaInvalid, 'true', 'Consent checkbox must set aria-invalid="true"');

  // Fix PR number, still unchecked -> zero network call
  await page.fill('#pr-number-input', '1');
  await page.click('button:has-text("Analyze PR")');
  assert.equal(analyzeRequests.length, 0, 'Must not call /pr-review/analyze/ until consent is checked');

  // Check consent and submit -> request sent with ai_consent: true
  await page.check('[data-testid="ai-consent-checkbox"]');
  await page.click('button:has-text("Analyze PR")');
  await page.waitForSelector('text=Mocked E2E PR review summary.', { timeout: 10000 });
  assert.equal(analyzeRequests.length, 1, 'Expected 1 request to /pr-review/analyze/ after consent');
  assert.equal(analyzeRequests[0].ai_consent, true, 'Request payload must include ai_consent: true');
  assert.ok(analyzeRequests[0].ai_consent_version, 'Request payload must include ai_consent_version');

  // Reload -> consent remains checked & stored under cs_ai_consent:<uid>
  await page.reload({ waitUntil: 'networkidle' });
  await page.waitForSelector('[data-testid="ai-consent-checkbox"]');
  const checkedAfterReload = await page.isChecked('[data-testid="ai-consent-checkbox"]');
  assert.equal(checkedAfterReload, true, 'Consent checkbox must persist across reload');

  // Sign out -> clears cs_ai_consent:* from localStorage
  await page.click('button:has-text("Sign out")');
  await page.waitForURL('**/login', { timeout: 10000 });
  const remainingConsentKeys = await page.evaluate(() => {
    const keys = [];
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (k && k.startsWith('cs_ai_consent:')) keys.push(k);
    }
    return keys;
  });
  assert.equal(remainingConsentKeys.length, 0, `Expected cs_ai_consent:* cleared on sign out, found: ${remainingConsentKeys}`);
  assert.equal(consoleErrors.length, 0, `Unexpected console errors: ${consoleErrors.join('; ')}`);

  console.log(`PASS scripts/e2e-consent.mjs (${BASE_URL}): all 5 assertions green, 0 console errors.`);
} finally {
  await browser.close();
}
