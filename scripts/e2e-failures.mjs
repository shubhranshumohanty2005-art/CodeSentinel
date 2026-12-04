#!/usr/bin/env node
/**
 * Playwright E2E regression test for all 7 user-facing failure modes.
 *
 * Verifies:
 *  1. Backend asleep (503 -> "Waking up the server, this can take up to a minute..." -> auto-retry succeeds)
 *  2. Upstash limit reached (fail-open backend returns 200 on /api/repos -> renders repos cleanly)
 *  3. All AI providers rate-limited (429 AI_RATE_LIMITED + retry_after -> friendly retry-after UI message)
 *  4. GitHub token revoked mid-session (401 GITHUB_TOKEN_EXPIRED -> clear Reconnect GitHub prompt)
 *  5. Org blocks OAuth apps (403 GITHUB_ORG_APPROVAL_REQUIRED -> message + GitHub OAuth approval link)
 *  6. Offline (navigator.onLine === false or network error with cached repos -> cached list + stale/offline indicator)
 *  7. 429 from per-user AI cap (Retry-After header/body -> clear retry time in minutes/seconds)
 *
 * Usage:
 *   node scripts/e2e-failures.mjs --url http://localhost:5173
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
const UID = 'e2e-failures-uid';

function readApiKey() {
  for (const file of ['.env', 'frontend/.env.production', 'frontend/.env']) {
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
    name: 'E2E Failure Tester',
    iat: now,
    exp: now + 3600,
  })}.sig`;
}

async function seedMockFirebaseAuth(page, baseUrl, apiKey, uid = UID) {
  const key = `firebase:authUser:${apiKey}:[DEFAULT]`;
  const nowStr = String(Date.now());
  const value = {
    uid,
    email: `${uid}@example.com`,
    emailVerified: true,
    isAnonymous: false,
    displayName: 'E2E Failure Tester',
    providerData: [{ providerId: 'github.com', uid: '99887', displayName: 'E2E Failure Tester', email: `${uid}@example.com` }],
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

async function createAuthedPage(browser, apiKey) {
  const contextOptions = STORAGE_STATE ? { storageState: STORAGE_STATE } : {};
  const context = await browser.newContext(contextOptions);
  const page = await context.newPage();

  const pageErrors = [];
  page.on('pageerror', (err) => pageErrors.push(String(err)));

  if (!STORAGE_STATE) {
    await seedMockFirebaseAuth(page, BASE_URL, apiKey);
    await page.route('**/identitytoolkit.googleapis.com/**', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          users: [{ localId: UID, email: `${UID}@example.com`, emailVerified: true, displayName: 'E2E Failure Tester' }],
        }),
      });
    });
  }

  return { context, page, pageErrors };
}

async function clearAppCaches(page, { keepConsent = false } = {}) {
  await page.evaluate((preserveConsent) => {
    for (let i = localStorage.length - 1; i >= 0; i--) {
      const k = localStorage.key(i);
      if (!k) continue;
      if (k === 'codesentinel_rq_cache_v1' || k.startsWith('cs_qcache_v1:')) {
        localStorage.removeItem(k);
      } else if (!preserveConsent && k.startsWith('cs_ai_consent:')) {
        localStorage.removeItem(k);
      }
    }
  }, keepConsent);
}

const browser = await chromium.launch();
try {
  const apiKey = readApiKey();

  // ── 1. Backend asleep (503 -> wake banner -> auto-retry succeeds) ───────────────
  {
    const { context, page, pageErrors } = await createAuthedPage(browser, apiKey);
    try {
      let repoAttempts = 0;
      await page.route('**/api/repos', async (route) => {
        repoAttempts += 1;
        if (repoAttempts === 1) {
          await route.fulfill({
            status: 503,
            contentType: 'application/json',
            body: JSON.stringify({ error: 'Service waking up' }),
          });
          return;
        }
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            repos: [{ id: 101, full_name: 'octo/woken-repo', private: false, default_branch: 'main', connected: true }],
          }),
        });
      });

      await page.goto(`${BASE_URL}/pr-review`, { waitUntil: 'domcontentloaded', timeout: 30000 });
      const wakeBanner = page.locator('[role="status"]', {
        hasText: 'Waking up the server, this can take up to a minute...',
      });
      await wakeBanner.waitFor({ state: 'visible', timeout: 10000 });

      await page.waitForSelector('select option[value="octo/woken-repo"]', { state: 'attached', timeout: 15000 });
      assert.equal(repoAttempts, 2, 'Expected exactly 2 /api/repos attempts during cold-start retry');
      assert.equal(pageErrors.length, 0, `Unexpected page errors: ${pageErrors.join('; ')}`);
      console.log('  [1/7] PASS Backend asleep (503 -> wake banner -> auto-retry recovery)');
    } finally {
      await context.close();
    }
  }

  // ── 2. Upstash limit reached (fail-open backend returns 200 on /api/repos) ────
  {
    const { context, page, pageErrors } = await createAuthedPage(browser, apiKey);
    try {
      await page.route('**/api/repos', async (route) => {
        await route.fulfill({
          status: 200,
          headers: {
            'X-Cache-Status': 'MISS',
            'Access-Control-Expose-Headers': 'X-Cache-Status',
          },
          contentType: 'application/json',
          body: JSON.stringify({
            repos: [{ id: 102, full_name: 'octo/fail-open-repo', private: true, default_branch: 'main', connected: true }],
          }),
        });
      });

      await page.goto(`${BASE_URL}/pr-review`, { waitUntil: 'networkidle', timeout: 30000 });
      await page.waitForSelector('select option[value="octo/fail-open-repo"]', { state: 'attached', timeout: 10000 });
      const alertCount = await page.locator('[role="alert"]').count();
      assert.equal(alertCount, 0, 'Expected zero alerts when fail-open /api/repos returns 200');
      assert.equal(pageErrors.length, 0, `Unexpected page errors: ${pageErrors.join('; ')}`);
      console.log('  [2/7] PASS Upstash limit reached (fail-open 200 on /api/repos)');
    } finally {
      await context.close();
    }
  }

  // ── 3 & 7. AI rate-limited (429 retry_after) & per-user cap (429 Retry-After) ─
  {
    const { context, page, pageErrors } = await createAuthedPage(browser, apiKey);
    try {
      await page.route('**/api/repos', async (route) => {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            repos: [{ id: 103, full_name: 'octo/ratelimit-repo', private: false, default_branch: 'main', connected: true }],
          }),
        });
      });

      let analyzeMode = 'providers_429';
      await page.route('**/api/pr-review/analyze/**', async (route) => {
        if (analyzeMode === 'providers_429') {
          await route.fulfill({
            status: 429,
            headers: {
              'Retry-After': '300',
              'Access-Control-Expose-Headers': 'Retry-After',
            },
            contentType: 'application/json',
            body: JSON.stringify({
              error: 'All AI providers are currently rate-limited. Please wait and retry.',
              code: 'AI_RATE_LIMITED',
              retry_after: 300,
            }),
          });
          return;
        }
        if (analyzeMode === 'user_cap_mixed') {
          await route.fulfill({
            status: 429,
            headers: {
              'Retry-After': '90',
              'Access-Control-Expose-Headers': 'Retry-After',
            },
            contentType: 'application/json',
            body: JSON.stringify({
              error: true,
              message: 'Rate limit exceeded. Try again in 90 seconds.',
              status_code: 429,
              code: 'RATE_LIMITED',
              retry_after: 90,
            }),
          });
          return;
        }
        // Header-only 429 without retry_after in JSON body
        await route.fulfill({
          status: 429,
          headers: {
            'Retry-After': '45',
            'Access-Control-Expose-Headers': 'Retry-After',
          },
          contentType: 'application/json',
          body: JSON.stringify({}),
        });
      });

      await page.goto(`${BASE_URL}/pr-review`, { waitUntil: 'networkidle', timeout: 30000 });
      await page.waitForSelector('select option[value="octo/ratelimit-repo"]', { state: 'attached', timeout: 10000 });
      await page.selectOption('select', 'octo/ratelimit-repo');
      await page.fill('#pr-number-input', '12');
      await page.check('[data-testid="ai-consent-checkbox"]');

      // Mode 3: All AI providers rate-limited (429 + retry_after: 300 -> 5 minutes)
      await page.click('button:has-text("Analyze PR")');
      const alert3 = page.locator('[role="alert"]');
      await alert3.waitFor({ state: 'visible', timeout: 10000 });
      const text3 = await alert3.innerText();
      assert.match(text3, /rate-limited/i, `Expected friendly rate-limit message, got: ${text3}`);
      assert.match(text3, /Retry in 5 minutes/i, `Expected "Retry in 5 minutes", got: ${text3}`);
      console.log('  [3/7] PASS All AI providers rate-limited (429 retry_after -> 5 minutes)');

      // Mode 7a: Per-user AI cap (429 + Retry-After: 90 -> 1 min 30 sec)
      analyzeMode = 'user_cap_mixed';
      await page.click('button:has-text("Analyze PR")');
      await page.waitForSelector('[data-testid="error-retry-after"]', { timeout: 10000 });
      const text7a = await alert3.innerText();
      assert.match(text7a, /Rate limit exceeded/i, `Expected per-user cap message, got: ${text7a}`);
      assert.match(text7a, /Retry in 1 min 30 sec/i, `Expected "Retry in 1 min 30 sec", got: ${text7a}`);

      // Mode 7b: Header-only Retry-After: 45 -> friendly fallback + 45 seconds
      analyzeMode = 'header_only';
      await page.click('button:has-text("Analyze PR")');
      await page.waitForFunction(
        () => document.querySelector('[data-testid="error-retry-after"]')?.textContent?.includes('45 seconds'),
        { timeout: 10000 }
      );
      const text7b = await alert3.innerText();
      assert.match(text7b, /Rate limit reached/i, `Expected friendly fallback message, got: ${text7b}`);
      assert.match(text7b, /Retry in 45 seconds/i, `Expected "Retry in 45 seconds", got: ${text7b}`);

      assert.equal(pageErrors.length, 0, `Unexpected page errors: ${pageErrors.join('; ')}`);
      console.log('  [7/7] PASS 429 per-user AI cap (Retry-After in minutes/seconds)');
    } finally {
      await context.close();
    }
  }

  // ── 4. GitHub token revoked mid-session (401 GITHUB_TOKEN_EXPIRED) ────────────
  {
    const { context, page, pageErrors } = await createAuthedPage(browser, apiKey);
    try {
      let reposExpired = false;
      await page.route('**/api/repos', async (route) => {
        if (reposExpired) {
          await route.fulfill({
            status: 401,
            contentType: 'application/json',
            body: JSON.stringify({
              error: 'GitHub token expired or revoked. Please reconnect GitHub.',
              code: 'GITHUB_TOKEN_EXPIRED',
              reconnect: true,
            }),
          });
          return;
        }
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            repos: [{ id: 104, full_name: 'octo/revoked-repo', private: false, default_branch: 'main', connected: true }],
          }),
        });
      });

      await page.route('**/api/pr-review/analyze/**', async (route) => {
        await route.fulfill({
          status: 401,
          contentType: 'application/json',
          body: JSON.stringify({
            error: 'GitHub token expired or revoked. Please reconnect GitHub.',
            code: 'GITHUB_TOKEN_EXPIRED',
            reconnect: true,
          }),
        });
      });

      await page.goto(`${BASE_URL}/pr-review`, { waitUntil: 'networkidle', timeout: 30000 });
      await page.waitForSelector('select option[value="octo/revoked-repo"]', { state: 'attached', timeout: 10000 });
      await page.selectOption('select', 'octo/revoked-repo');
      await page.fill('#pr-number-input', '5');
      await page.check('[data-testid="ai-consent-checkbox"]');
      await page.click('button:has-text("Analyze PR")');

      const reconnectBtn = page.locator('[role="alert"] button:has-text("Reconnect GitHub")');
      await reconnectBtn.waitFor({ state: 'visible', timeout: 10000 });
      const alertText = await page.locator('[role="alert"]').first().innerText();
      assert.match(alertText, /expired or revoked/i, `Expected revoked token message, got: ${alertText}`);

      // Also verify /api/repos returning 401 GITHUB_TOKEN_EXPIRED renders Reconnect GitHub in RepoSelect
      reposExpired = true;
      await clearAppCaches(page, { keepConsent: true });
      await page.reload({ waitUntil: 'networkidle', timeout: 30000 });
      await page.locator('[role="alert"] button:has-text("Reconnect GitHub")').waitFor({ state: 'visible', timeout: 15000 });

      assert.equal(pageErrors.length, 0, `Unexpected page errors: ${pageErrors.join('; ')}`);
      console.log('  [4/7] PASS GitHub token revoked mid-session (401 GITHUB_TOKEN_EXPIRED -> Reconnect GitHub)');
    } finally {
      await context.close();
    }
  }

  // ── 5. Org blocks OAuth apps (403 GITHUB_ORG_APPROVAL_REQUIRED) ───────────────
  {
    const { context, page, pageErrors } = await createAuthedPage(browser, apiKey);
    try {
      const approvalUrl = 'https://github.com/settings/connections/applications/test-client-123';
      await page.route('**/api/repos', async (route) => {
        await route.fulfill({
          status: 403,
          contentType: 'application/json',
          body: JSON.stringify({
            error: 'Your organization restricts third-party OAuth app access.',
            code: 'GITHUB_ORG_APPROVAL_REQUIRED',
            approval_url: approvalUrl,
          }),
        });
      });

      await page.goto(`${BASE_URL}/pr-review`, { waitUntil: 'networkidle', timeout: 30000 });
      const approvalLink = page.locator('[role="alert"] a:has-text("Request / Grant Org Approval")');
      await approvalLink.waitFor({ state: 'visible', timeout: 15000 });
      const href = await approvalLink.getAttribute('href');
      assert.equal(href, approvalUrl, `Expected org approval link ${approvalUrl}, got ${href}`);
      const alertText = await page.locator('[role="alert"]').first().innerText();
      assert.match(alertText, /organization restricts/i, `Expected org restriction message, got: ${alertText}`);
      assert.equal(pageErrors.length, 0, `Unexpected page errors: ${pageErrors.join('; ')}`);
      console.log('  [5/7] PASS Org blocks OAuth apps (403 GITHUB_ORG_APPROVAL_REQUIRED -> approval link)');
    } finally {
      await context.close();
    }
  }

  // ── 6. Offline with cached repos -> cached list renders with stale/offline indicator
  {
    const { context, page, pageErrors } = await createAuthedPage(browser, apiKey);
    try {
      let abortReposNetwork = false;
      await page.route('**/api/repos', async (route) => {
        if (abortReposNetwork) {
          await route.abort('failed');
          return;
        }
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            repos: [
              { id: 201, full_name: 'octo/cached-alpha', private: false, default_branch: 'main', connected: true },
              { id: 202, full_name: 'octo/cached-beta', private: true, default_branch: 'main', connected: false },
            ],
          }),
        });
      });

      await page.goto(`${BASE_URL}/pr-review`, { waitUntil: 'networkidle', timeout: 30000 });
      await page.waitForSelector('select option[value="octo/cached-alpha"]', { state: 'attached', timeout: 10000 });

      // Wait until React Query persister flushes to localStorage
      await page.waitForFunction(
        () => Boolean(localStorage.getItem('codesentinel_rq_cache_v1')?.includes('octo/cached-alpha')),
        { timeout: 10000 }
      );

      // 6a: Browser transitions offline in-session -> cached repos remain selectable + offline indicator appears
      await context.setOffline(true);
      const staleBanner = page.locator('[data-testid="repos-stale-indicator"]');
      await staleBanner.waitFor({ state: 'visible', timeout: 10000 });
      const offlineText = await staleBanner.innerText();
      assert.match(offlineText, /Offline/i, `Expected offline indicator, got: ${offlineText}`);
      assert.match(offlineText, /cached repositories/i, `Expected cached repos text, got: ${offlineText}`);
      assert.equal(
        await page.locator('select option[value="octo/cached-alpha"]').count(),
        1,
        'Cached repo option must remain rendered when offline'
      );

      // 6b: Stale localStorage cache + network error on reload -> cached repos still render with stale indicator
      await context.setOffline(false);
      await page.evaluate(() => {
        const raw = localStorage.getItem('codesentinel_rq_cache_v1');
        if (!raw) return;
        const parsed = JSON.parse(raw);
        for (const q of parsed?.clientState?.queries || []) {
          if (q?.state?.dataUpdatedAt) {
            q.state.dataUpdatedAt = Date.now() - 10 * 60 * 1000; // 10 min ago (stale > 5m, within 30m GC)
          }
        }
        localStorage.setItem('codesentinel_rq_cache_v1', JSON.stringify(parsed));
      });
      abortReposNetwork = true;
      await page.reload({ waitUntil: 'networkidle', timeout: 30000 });
      await page.waitForSelector('select option[value="octo/cached-beta"]', { state: 'attached', timeout: 10000 });
      await staleBanner.waitFor({ state: 'visible', timeout: 15000 });
      const staleReloadText = await staleBanner.innerText();
      assert.match(staleReloadText, /cached repositories/i, `Expected stale indicator on failed refresh, got: ${staleReloadText}`);

      // 6c: Fresh page mount with navigator.onLine === false + localStorage cache -> immediate cached list + offline badge
      const offlinePage = await context.newPage();
      offlinePage.on('pageerror', (err) => pageErrors.push(String(err)));
      await offlinePage.addInitScript(() => {
        Object.defineProperty(navigator, 'onLine', {
          get: () => false,
          configurable: true,
        });
      });
      await offlinePage.goto(`${BASE_URL}/pr-review`, { waitUntil: 'domcontentloaded', timeout: 30000 });
      await offlinePage.waitForSelector('select option[value="octo/cached-alpha"]', { state: 'attached', timeout: 10000 });
      const coldOfflineBanner = offlinePage.locator('[data-testid="repos-stale-indicator"]');
      await coldOfflineBanner.waitFor({ state: 'visible', timeout: 10000 });
      assert.match(await coldOfflineBanner.innerText(), /Offline.*cached repositories/i);
      await offlinePage.close();

      assert.equal(pageErrors.length, 0, `Unexpected page errors: ${pageErrors.join('; ')}`);
      console.log('  [6/7] PASS Offline with cached repos (live offline + stale reload + navigator.onLine=false)');
    } finally {
      await context.close();
    }
  }

  console.log(`PASS scripts/e2e-failures.mjs (${BASE_URL}): all 7 failure modes verified cleanly.`);
} finally {
  await browser.close();
}
