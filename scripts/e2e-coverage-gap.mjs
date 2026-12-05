#!/usr/bin/env node
/**
 * Playwright mocked E2E verification for Test Coverage Gap Finder (/coverage-gaps).
 *
 * Verifies:
 *  1. Consent validation: leaving consent unchecked and clicking "Find Coverage Gaps" displays an
 *     inline role="alert" error, sets aria-invalid="true", and sends ZERO requests to /api/coverage-gaps/.
 *  2. Checked consent + PR #18: mocked response (gapScore: 50, Covered / Possibly covered / Uncovered,
 *     risk hint, AI suggested test outline) renders findings, shows "Copy report", and clicking
 *     "Generate tests" navigates to /test-scaffold?repo=...&file=...&function=... with pre-filled values.
 *  3. Mocked 429 (retry_after: 120 -> "2 minutes") and 200 with aiStatus: 'unavailable' render
 *     friendly notices with zero uncaught page errors.
 *
 * Usage:
 *   node scripts/e2e-coverage-gap.mjs --url http://localhost:5173
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { chromium } from 'playwright';

const args = process.argv.slice(2);
function resolveBaseUrl() {
  const idx = args.indexOf('--url');
  if (idx !== -1 && args[idx + 1]) return args[idx + 1].replace(/\/$/, '');
  const positional = args.find((a) => !a.startsWith('-'));
  return (positional || 'http://localhost:5173').replace(/\/$/, '');
}
function getArg(name, fallback) {
  const idx = args.indexOf(name);
  return idx !== -1 && args[idx + 1] ? args[idx + 1] : fallback;
}

const BASE_URL = resolveBaseUrl();
const STORAGE_STATE = getArg('--storage-state', '');
const UID = 'e2e-coverage-gap-uid';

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
    name: 'E2E Coverage Gap Tester',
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
    displayName: 'E2E Coverage Gap Tester',
    providerData: [
      { providerId: 'github.com', uid: '54323', displayName: 'E2E Coverage Gap Tester', email: `${uid}@example.com` },
    ],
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

function buildMockReport(aiUnavailable = false) {
  const gaps = [
    {
      id: 'gap-uncovered-1',
      file: 'src/billing/pricing.js',
      function: 'calculateDiscount',
      symbol: 'calculateDiscount',
      line: 42,
      status: 'Uncovered',
      coverageStatus: 'Uncovered',
      riskHint: 'Handles negative totals and currency rounding edge cases without any matching test reference.',
      risk: 'high',
      suggestedTestOutline: aiUnavailable
        ? ''
        : 'Test calculateDiscount with negative subtotal, 0% coupon, and 100% cap boundary.',
      testOutline: aiUnavailable
        ? ''
        : 'Test calculateDiscount with negative subtotal, 0% coupon, and 100% cap boundary.',
    },
    {
      id: 'gap-possibly-1',
      file: 'src/utils/normalize.js',
      function: 'normalizePayload',
      symbol: 'normalizePayload',
      line: 19,
      status: 'Possibly covered',
      coverageStatus: 'Possibly covered',
      riskHint: 'Name appears in integration helper but lacks dedicated unit assertions for null fields.',
      risk: 'medium',
      suggestedTestOutline: aiUnavailable ? '' : 'Add unit test verifying null and empty string normalization.',
      testOutline: aiUnavailable ? '' : 'Add unit test verifying null and empty string normalization.',
    },
    {
      id: 'gap-covered-1',
      file: 'src/config/parser.js',
      function: 'parseConfig',
      symbol: 'parseConfig',
      line: 8,
      status: 'Covered',
      coverageStatus: 'Covered',
      riskHint: 'Referenced directly in tests/parser.test.js.',
      risk: 'low',
      suggestedTestOutline: '',
      testOutline: '',
    },
  ];

  return {
    repo: 'octo/demo-repo',
    pr_number: 18,
    gapScore: 50,
    score: 50,
    filesAnalyzed: 3,
    partial: false,
    partialMessage: '',
    counts: {
      total: 3,
      covered: 1,
      possiblyCovered: 1,
      uncovered: 1,
    },
    gaps,
    findings: gaps,
    symbols: gaps,
    aiStatus: aiUnavailable ? 'unavailable' : 'ok',
    aiProvider: aiUnavailable ? null : 'nvidia',
    aiMessage: aiUnavailable
      ? 'AI test outline suggestions are temporarily unavailable. Showing deterministic coverage gap findings.'
      : '',
    aiSummary: aiUnavailable
      ? null
      : {
          overview: '1 uncovered high-risk billing function and 1 possibly covered normalizer detected in PR #18.',
          suggestedTestOutlines: [
            'src/billing/pricing.js#calculateDiscount: test negative totals, rounding, and 100% cap.',
            'src/utils/normalize.js#normalizePayload: test null and malformed nested objects.',
          ],
        },
  };
}

const browser = await chromium.launch();
try {
  const apiKey = readApiKey();
  const contextOptions = STORAGE_STATE ? { storageState: STORAGE_STATE } : {};
  const context = await browser.newContext(contextOptions);
  await context.addInitScript(() => {
    window.__copiedTexts = [];
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: async (txt) => {
          window.__copiedTexts.push(String(txt));
        },
        readText: async () => window.__copiedTexts.at(-1) || '',
      },
    });
  });
  const page = await context.newPage();

  const consoleErrors = [];
  const pageErrors = [];
  page.on('console', (m) => {
    if (m.type() === 'error') consoleErrors.push(m.text());
  });
  page.on('pageerror', (err) => pageErrors.push(String(err)));

  if (!STORAGE_STATE) {
    await seedMockFirebaseAuth(page, BASE_URL, apiKey);
    await page.route('**/identitytoolkit.googleapis.com/**', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          users: [{ localId: UID, email: `${UID}@example.com`, emailVerified: true, displayName: 'E2E Coverage Gap Tester' }],
        }),
      });
    });
    await page.route('**/securetoken.googleapis.com/**', async (route) => {
      const token = makeFakeJwt(UID);
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          access_token: token,
          expires_in: '3600',
          token_type: 'Bearer',
          refresh_token: 'e2e-refresh-token',
          id_token: token,
          user_id: UID,
          project_id: 'e2e-project',
        }),
      });
    });
  }

  let mockMode = 'findings';
  const requests = [];
  const pollRequests = [];
  let dropPollCount = 0;

  await page.route('**/api/**', async (route) => {
    const req = route.request();
    const url = req.url();

    if (url.includes('/api/repos')) {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          repos: [{ id: 101, full_name: 'octo/demo-repo', private: false, default_branch: 'main', connected: true }],
        }),
      });
    }

    if (url.includes('/api/jobs/')) {
      pollRequests.push(url);
      dropPollCount += 1;
      if (dropPollCount === 1) {
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            job: { status: 'running', percent: 75, message: 'Matching 12 changed symbols against tests...' },
          }),
        });
      }
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          job: { status: 'done', report: buildMockReport(false) },
        }),
      });
    }

    if (url.includes('/api/coverage-gaps/')) {
      let body = {};
      try {
        body = req.postDataJSON?.() || {};
      } catch {
        body = {};
      }
      requests.push({ url, body, mode: mockMode });

      if (mockMode === 'rate_limit') {
        return route.fulfill({
          status: 429,
          headers: { 'Retry-After': '120' },
          contentType: 'application/json',
          body: JSON.stringify({
            error: 'Daily coverage gap analysis limit reached.',
            code: 'RATE_LIMITED',
            retry_after: 120,
          }),
        });
      }

      const wantsSse =
        url.includes('stream=true') || (req.headers()['accept'] || '').includes('text/event-stream');
      const jobId = `cov-gap-${requests.length}`;

      if (wantsSse && mockMode === 'sse_drop') {
        const sse =
          `event: progress\ndata: ${JSON.stringify({ job_id: jobId, status: 'running', percent: 35, message: 'Parsing PR functions...' })}\n\n`;
        return route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
      }

      if (wantsSse && mockMode === 'sse_error') {
        const sse =
          [
            `event: progress\ndata: ${JSON.stringify({ job_id: jobId, status: 'running', percent: 25, message: 'Parsing PR functions...' })}`,
            `event: error\ndata: ${JSON.stringify({ error: 'Coverage analyzer failed upstream', status_code: 502, code: 'UPSTREAM_ERROR' })}`,
          ].join('\n\n') + '\n\n';
        return route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
      }

      const report = buildMockReport(mockMode === 'ai_unavailable');
      if (mockMode === 'partial') {
        report.partial = true;
        report.partialMessage = 'PR truncated at 50 changed files / 100 functions.';
      }
      const payload = { job_id: jobId, report, cached: false };

      if (wantsSse) {
        const sse =
          [
            `event: progress\ndata: ${JSON.stringify({ job_id: jobId, status: 'running', percent: 55, message: 'Cross-checking changed symbols against test files...' })}`,
            `event: result\ndata: ${JSON.stringify(payload)}`,
          ].join('\n\n') + '\n\n';
        return route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
      }
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(payload) });
    }

    return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
  });

  // ── Test 1: Unchecked consent validation ────────────────────────────────────
  await page.goto(`${BASE_URL}/coverage-gaps`, { waitUntil: 'networkidle', timeout: 30000 });
  await page.waitForSelector('[data-testid="ai-consent-checkbox"]', { timeout: 15000 });

  await page.evaluate(() => {
    for (let i = localStorage.length - 1; i >= 0; i--) {
      const k = localStorage.key(i);
      if (k && k.includes('consent')) localStorage.removeItem(k);
    }
  });
  await page.reload({ waitUntil: 'networkidle' });
  await page.waitForSelector('[data-testid="ai-consent-checkbox"]', { timeout: 15000 });

  await page.locator('select').first().selectOption('octo/demo-repo');
  const prInput = page.locator('input[inputmode="numeric"], input[type="number"], input[placeholder*="PR"]').first();

  assert.equal(consoleErrors.length, 0, `Expected 0 console errors on initial load, got: ${consoleErrors.join('; ')}`);
  await prInput.fill('0');
  await page.getByRole('button', { name: /Find Coverage Gaps/i }).click();
  const invalidAlerts = await page.locator('[role="alert"]').allInnerTexts();
  assert.ok(
    invalidAlerts.some((t) => /valid|positive|pr number/i.test(t)),
    `Expected inline PR validation role="alert" for PR 0, got: ${JSON.stringify(invalidAlerts)}`
  );
  assert.equal(requests.length, 0, 'Must send ZERO requests for invalid PR number 0');

  await prInput.fill('18');
  await page.getByRole('button', { name: /Find Coverage Gaps/i }).click();

  const alertsText = await page.locator('[role="alert"]').allInnerTexts();
  assert.ok(
    alertsText.some((t) => /consent/i.test(t)),
    `Expected inline consent role="alert", got: ${JSON.stringify(alertsText)}`
  );
  const ariaInvalid = await page.locator('[data-testid="ai-consent-checkbox"]').getAttribute('aria-invalid');
  assert.equal(ariaInvalid, 'true', 'Consent checkbox must set aria-invalid="true" when unchecked on submit');
  assert.equal(requests.length, 0, 'Must send ZERO requests to /api/coverage-gaps/ when consent is unchecked');
  console.log('[1/3] PASS Consent validation (role="alert", aria-invalid="true", 0 network requests)');

  // ── Test 2: Checked consent + PR #18 -> findings, Copy report, Generate tests ─
  mockMode = 'findings';
  await page.check('[data-testid="ai-consent-checkbox"]');
  await page.getByRole('button', { name: /Find Coverage Gaps/i }).click();

  await page.waitForFunction(() => document.body.innerText.includes('calculateDiscount'), { timeout: 10000 });
  assert.equal(requests.length, 1, 'Expected 1 request to /api/coverage-gaps/ after checking consent');

  const bodyText = await page.evaluate(() => document.body.innerText);
  assert.ok(bodyText.includes('50'), 'gapScore 50 must render');
  assert.ok(
    /Covered/i.test(bodyText) && /Possibly covered/i.test(bodyText) && /Uncovered/i.test(bodyText),
    'Covered, Possibly covered, and Uncovered statuses must render'
  );
  assert.ok(bodyText.includes('Handles negative totals'), 'Risk hint must render');
  assert.ok(
    bodyText.includes('Test calculateDiscount with negative subtotal') || bodyText.includes('100% cap'),
    'AI suggested test outline must render'
  );

  const copyBtn = page.getByRole('button', { name: /Copy report/i });
  await copyBtn.waitFor({ state: 'visible', timeout: 5000 });
  await copyBtn.click();
  await page.getByRole('button', { name: /Copied report/i }).waitFor({ state: 'visible', timeout: 5000 });
  const copiedTexts = await page.evaluate(() => window.__copiedTexts);
  assert.equal(copiedTexts.length, 1, 'Copy report must write markdown to clipboard');
  assert.ok(copiedTexts[0].includes('calculateDiscount'), 'Copied report must include finding symbol');

  await page.setViewportSize({ width: 390, height: 844 });
  const mobileOverflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
  assert.equal(mobileOverflow, false, 'CoverageGaps results must not overflow horizontally at 390px viewport');
  await page.setViewportSize({ width: 1280, height: 720 });

  // Test 3 preview check before navigation, or check 429 & AI fallback first then navigate:
  // Running 429 + AI fallback on /coverage-gaps first, then clicking "Generate tests" from findings
  // keeps flow deterministic without having to re-navigate back to /coverage-gaps.

  // ── Test 3: 429 rate-limit UI & AI-unavailable fallback ─────────────────────
  mockMode = 'rate_limit';
  await page.getByRole('button', { name: /Find Coverage Gaps/i }).click();
  await page.waitForFunction(
    () => /2 minutes/i.test(document.body.innerText) && /limit|rate/i.test(document.body.innerText),
    { timeout: 10000 }
  );

  mockMode = 'ai_unavailable';
  await page.getByRole('button', { name: /Find Coverage Gaps/i }).click();
  await page.waitForFunction(
    () =>
      /unavailable/i.test(document.body.innerText) &&
      document.body.innerText.includes('calculateDiscount') &&
      /Uncovered/i.test(document.body.innerText),
    { timeout: 10000 }
  );
  console.log('[2/5] PASS 429 rate-limit ("2 minutes") + AI-unavailable fallback');

  // ── Test 3: Dropped SSE stream -> intermediate progress + polling recovery ──
  mockMode = 'sse_drop';
  dropPollCount = 0;
  const pollsBeforeDrop = pollRequests.length;
  await page.getByRole('button', { name: /Find Coverage Gaps/i }).click();

  await page.waitForFunction(
    () => document.body.innerText.includes('Connection interrupted, checking job status...'),
    { timeout: 5000 }
  );
  await page.waitForFunction(
    () => document.body.innerText.includes('Matching 12 changed symbols against tests...'),
    { timeout: 8000 }
  );
  await page.waitForFunction(() => document.body.innerText.includes('calculateDiscount'), { timeout: 10000 });
  assert.ok(pollRequests.length - pollsBeforeDrop >= 2, 'Expected polling recovery to call /api/jobs/');
  console.log('[3/5] PASS Dropped SSE stream recovered via polling with intermediate progress visible');

  // ── Test 4: SSE error event + "Try again" refreshes & recovers ──────────────
  mockMode = 'sse_error';
  const pollsBeforeErr = pollRequests.length;
  const reqsBeforeErr = requests.length;
  await page.getByRole('button', { name: /Find Coverage Gaps/i }).click();

  await page.waitForFunction(
    () => document.body.innerText.includes('Coverage analyzer failed upstream'),
    { timeout: 10000 }
  );
  assert.equal(pollRequests.length, pollsBeforeErr, 'Must NOT poll /api/jobs/ when SSE emits event: error');

  const cookieAccept = page.locator('[aria-label="Cookie consent"] button', { hasText: /Accept all/i });
  if (await cookieAccept.isVisible().catch(() => false)) {
    await cookieAccept.click();
  }
  mockMode = 'partial';
  await page.getByRole('button', { name: /Try again/i }).click();
  await page.waitForFunction(
    () =>
      document.body.innerText.includes('Partial coverage analysis') &&
      document.body.innerText.includes('50 changed files / 100 functions'),
    { timeout: 10000 }
  );

  mockMode = 'findings';
  await page.getByRole('button', { name: /Find Coverage Gaps/i }).click();
  await page.waitForFunction(() => document.body.innerText.includes('calculateDiscount'), { timeout: 10000 });
  assert.equal(requests.length, reqsBeforeErr + 3, 'Expected Try again + partial + fresh scan requests');
  console.log('[4/5] PASS SSE error + "Try again" + partial banner recovery');

  // Test "Generate tests" deep link to /test-scaffold from rendered findings

  const genTestsTrigger = page.getByRole('button', { name: /Generate tests/i }).first();
  if (await genTestsTrigger.count()) {
    await genTestsTrigger.click();
  } else {
    await page.getByRole('link', { name: /Generate tests/i }).first().click();
  }

  await page.waitForURL(/\/test-scaffold\?/, { timeout: 10000 });
  const navUrl = new URL(page.url());
  assert.equal(navUrl.pathname, '/test-scaffold', 'Must navigate to /test-scaffold');
  assert.equal(navUrl.searchParams.get('repo'), 'octo/demo-repo', 'Query param repo must match');
  assert.equal(navUrl.searchParams.get('file'), 'src/billing/pricing.js', 'Query param file must match');
  assert.equal(navUrl.searchParams.get('function'), 'calculateDiscount', 'Query param function must match');

  await page.waitForFunction(
    () => {
      const sel = document.querySelector('select');
      const inputs = Array.from(document.querySelectorAll('input'));
      return (
        sel?.value === 'octo/demo-repo' &&
        inputs.some((el) => el.value === 'src/billing/pricing.js') &&
        inputs.some((el) => el.value === 'calculateDiscount')
      );
    },
    { timeout: 10000 }
  );

  assert.equal(pageErrors.length, 0, `Unexpected uncaught pageErrors: ${pageErrors.join('; ')}`);
  console.log(`[5/5] PASS Findings, Copy report, and "Generate tests" pre-fill at /test-scaffold (pageErrors=0, consoleErrors=${consoleErrors.length})`);
  console.log(`PASS scripts/e2e-coverage-gap.mjs (${BASE_URL}): all 5 E2E checks green, pageErrors=0.`);
} finally {
  await browser.close();
}
