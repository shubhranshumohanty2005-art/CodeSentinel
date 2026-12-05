#!/usr/bin/env node
/**
 * Playwright mocked E2E verification for Breaking Change Detector (/breaking-changes).
 *
 * Verifies:
 *  1. Consent validation: leaving consent unchecked and clicking "Detect Breaking Changes" displays
 *     an inline role="alert" error, sets aria-invalid="true", and sends ZERO requests to /api/breaking-changes/.
 *  2. Checked consent + PR #22: mocked response (verdict: 'Likely breaking', counts, redacted
 *     before/after snippets, stillReferenced: true, affected, migrationNote,
 *     aiSummary.recommendedBump: 'major') renders findings & "Copy report" cleanly, and NEVER exposes
 *     the raw fake secret in the DOM.
 *  3. Mocked 429 (retry_after: 120 -> "2 minutes") and 200 with aiStatus: 'unavailable' render
 *     friendly notices with zero uncaught page errors.
 *
 * Usage:
 *   node scripts/e2e-breaking-change.mjs --url http://localhost:5173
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
const UID = 'e2e-breaking-change-uid';
const FAKE_RAW_SECRET = 'AKIAIOSFODNN7EXAMPLEXY';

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
    name: 'E2E Breaking Change Tester',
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
    displayName: 'E2E Breaking Change Tester',
    providerData: [
      { providerId: 'github.com', uid: '54324', displayName: 'E2E Breaking Change Tester', email: `${uid}@example.com` },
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
  const changes = [
    {
      id: 'brk-1',
      category: 'signature_change',
      type: 'signature_change',
      severity: 'high',
      file: 'src/services/billingClient.js',
      line: 18,
      symbol: 'chargeCustomer',
      title: 'Required parameter added to exported chargeCustomer()',
      beforeSnippet: '- export async function chargeCustomer(customerId, amount, key = "AKIA******XY")',
      afterSnippet: '+ export async function chargeCustomer(customerId, amount, currency, idempotencyKey)',
      before: 'export async function chargeCustomer(customerId, amount, key = "AKIA******XY")',
      after: 'export async function chargeCustomer(customerId, amount, currency, idempotencyKey)',
      stillReferenced: true,
      affected: ['src/api/orders.js:44', 'src/workers/billing.js:19'],
      affectedFiles: ['src/api/orders.js:44', 'src/workers/billing.js:19'],
      migrationNote: 'Pass currency (e.g. "USD") and idempotencyKey to all chargeCustomer() callers.',
    },
    {
      id: 'brk-2',
      category: 'removed_symbol',
      type: 'removed_symbol',
      severity: 'high',
      file: 'src/routes/v1/webhooks.py',
      line: 9,
      symbol: 'POST /api/v1/webhooks/legacy',
      title: 'Removed v1 legacy webhook route',
      beforeSnippet: '- path("webhooks/legacy", legacy_webhook_view)',
      afterSnippet: '+ # removed in PR #22',
      before: 'path("webhooks/legacy", legacy_webhook_view)',
      after: '# removed in PR #22',
      stillReferenced: false,
      affected: [],
      affectedFiles: [],
      migrationNote: 'Update webhook consumers to POST /api/v2/webhooks before deploying.',
    },
  ];

  return {
    repo: 'octo/demo-repo',
    pr_number: 22,
    verdict: 'Likely breaking',
    riskScore: 82,
    filesAnalyzed: 4,
    partial: false,
    partialMessage: '',
    counts: {
      total: 2,
      totalBreaking: 2,
      removedSymbols: 1,
      signatureChanges: 1,
      routeOrSchemaChanges: 1,
      stillReferenced: 1,
    },
    findings: changes,
    breakingChanges: changes,
    changes,
    aiStatus: aiUnavailable ? 'unavailable' : 'ok',
    aiProvider: aiUnavailable ? null : 'nvidia',
    aiMessage: aiUnavailable
      ? 'AI migration summary is temporarily unavailable. Showing deterministic breaking-change findings.'
      : '',
    aiSummary: aiUnavailable
      ? null
      : {
          overview: 'Exported function signature change on chargeCustomer() breaks 2 internal callers and removes a public route.',
          recommendedBump: 'major',
          migrationSteps: [
            'Bump package version as major (semver).',
            'Update src/api/orders.js:44 and src/workers/billing.js:19 to pass currency and idempotencyKey.',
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
          users: [{ localId: UID, email: `${UID}@example.com`, emailVerified: true, displayName: 'E2E Breaking Change Tester' }],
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
            job: { status: 'running', percent: 75, message: 'Checking 9 callers across repository...' },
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

    if (url.includes('/api/breaking-changes/')) {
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
            error: 'Daily breaking change detection limit reached.',
            code: 'RATE_LIMITED',
            retry_after: 120,
          }),
        });
      }

      const wantsSse =
        url.includes('stream=true') || (req.headers()['accept'] || '').includes('text/event-stream');
      const jobId = `brk-chg-${requests.length}`;

      if (wantsSse && mockMode === 'sse_drop') {
        const sse =
          `event: progress\ndata: ${JSON.stringify({ job_id: jobId, status: 'running', percent: 35, message: 'Extracting exported symbols...' })}\n\n`;
        return route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
      }

      if (wantsSse && mockMode === 'sse_error') {
        const sse =
          [
            `event: progress\ndata: ${JSON.stringify({ job_id: jobId, status: 'running', percent: 25, message: 'Extracting exported symbols...' })}`,
            `event: error\ndata: ${JSON.stringify({ error: 'Breaking change analyzer failed upstream', status_code: 502, code: 'UPSTREAM_ERROR' })}`,
          ].join('\n\n') + '\n\n';
        return route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
      }

      const report = buildMockReport(mockMode === 'ai_unavailable');
      if (mockMode === 'partial') {
        report.partial = true;
        report.partialMessage = 'Skipped 20 oversized caller files (>250 KB); partial caller scan.';
      }
      const payload = { job_id: jobId, report, cached: false };

      if (wantsSse) {
        const sse =
          [
            `event: progress\ndata: ${JSON.stringify({ job_id: jobId, status: 'running', percent: 55, message: 'Checking exported APIs and cross-file references...' })}`,
            `event: result\ndata: ${JSON.stringify(payload)}`,
          ].join('\n\n') + '\n\n';
        return route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
      }
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(payload) });
    }

    return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
  });

  // ── Test 1: Unchecked consent validation ────────────────────────────────────
  await page.goto(`${BASE_URL}/breaking-changes`, { waitUntil: 'networkidle', timeout: 30000 });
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
  await page.getByRole('button', { name: /Detect Breaking Changes/i }).click();
  const invalidAlerts = await page.locator('[role="alert"]').allInnerTexts();
  assert.ok(
    invalidAlerts.some((t) => /valid|positive|pr number/i.test(t)),
    `Expected inline PR validation role="alert" for PR 0, got: ${JSON.stringify(invalidAlerts)}`
  );
  assert.equal(requests.length, 0, 'Must send ZERO requests for invalid PR number 0');

  await prInput.fill('22');
  await page.getByRole('button', { name: /Detect Breaking Changes/i }).click();

  const alertsText = await page.locator('[role="alert"]').allInnerTexts();
  assert.ok(
    alertsText.some((t) => /consent/i.test(t)),
    `Expected inline consent role="alert", got: ${JSON.stringify(alertsText)}`
  );
  const ariaInvalid = await page.locator('[data-testid="ai-consent-checkbox"]').getAttribute('aria-invalid');
  assert.equal(ariaInvalid, 'true', 'Consent checkbox must set aria-invalid="true" when unchecked on submit');
  assert.equal(requests.length, 0, 'Must send ZERO requests to /api/breaking-changes/ when consent is unchecked');
  console.log('[1/3] PASS Consent validation (role="alert", aria-invalid="true", 0 network requests)');

  // ── Test 2: Checked consent + PR #22 -> Likely breaking, redacted snippets ──
  mockMode = 'findings';
  await page.check('[data-testid="ai-consent-checkbox"]');
  await page.getByRole('button', { name: /Detect Breaking Changes/i }).click();

  await page.waitForFunction(() => document.body.innerText.includes('chargeCustomer'), { timeout: 10000 });
  assert.equal(requests.length, 1, 'Expected 1 request to /api/breaking-changes/ after checking consent');

  const bodyText = await page.evaluate(() => document.body.innerText);
  assert.ok(/Likely breaking/i.test(bodyText), 'Verdict "Likely breaking" must render');
  assert.ok(!bodyText.includes(FAKE_RAW_SECRET), 'Raw fake secret must NEVER appear in the DOM');
  assert.ok(bodyText.includes('AKIA******XY'), 'Redacted before/after snippet must render');
  assert.ok(
    bodyText.includes('src/api/orders.js') && bodyText.includes('src/workers/billing.js'),
    'Affected callers for stillReferenced finding must render'
  );
  assert.ok(
    bodyText.includes('Pass currency') || bodyText.includes('idempotencyKey'),
    'Migration note must render'
  );
  assert.ok(/\bmajor\b/i.test(bodyText), 'Recommended bump "major" must render');

  const copyBtn = page.getByRole('button', { name: /Copy report/i });
  await copyBtn.waitFor({ state: 'visible', timeout: 5000 });
  await copyBtn.click();
  await page.getByRole('button', { name: /Copied report/i }).waitFor({ state: 'visible', timeout: 5000 });
  const copiedTexts = await page.evaluate(() => window.__copiedTexts);
  assert.equal(copiedTexts.length, 1, 'Copy report must write markdown to clipboard');
  assert.ok(copiedTexts[0].includes('chargeCustomer'), 'Copied report must include breaking symbol');
  assert.ok(!copiedTexts[0].includes(FAKE_RAW_SECRET), 'Copied report must NEVER contain raw fake secret');

  await page.setViewportSize({ width: 390, height: 844 });
  const mobileOverflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
  assert.equal(mobileOverflow, false, 'BreakingChanges results must not overflow horizontally at 390px viewport');
  await page.setViewportSize({ width: 1280, height: 720 });
  console.log('[2/3] PASS Breaking changes report (Likely breaking, redacted snippets, Copy report, mobile 390px)');

  // ── Test 3: 429 rate-limit UI & AI-unavailable fallback ─────────────────────
  mockMode = 'rate_limit';
  await page.getByRole('button', { name: /Detect Breaking Changes/i }).click();
  await page.waitForFunction(
    () => /2 minutes/i.test(document.body.innerText) && /limit|rate/i.test(document.body.innerText),
    { timeout: 10000 }
  );

  mockMode = 'ai_unavailable';
  await page.getByRole('button', { name: /Detect Breaking Changes/i }).click();
  await page.waitForFunction(
    () =>
      /unavailable/i.test(document.body.innerText) &&
      document.body.innerText.includes('chargeCustomer') &&
      /Likely breaking/i.test(document.body.innerText),
    { timeout: 10000 }
  );

  assert.equal(pageErrors.length, 0, `Unexpected uncaught pageErrors: ${pageErrors.join('; ')}`);
  console.log(`[3/5] PASS 429 rate-limit ("2 minutes") + AI-unavailable fallback`);

  // ── Test 4: Dropped SSE stream -> intermediate progress + polling recovery ──
  mockMode = 'sse_drop';
  dropPollCount = 0;
  const pollsBeforeDrop = pollRequests.length;
  await page.getByRole('button', { name: /Detect Breaking Changes/i }).click();

  await page.waitForFunction(
    () => document.body.innerText.includes('Connection interrupted, checking job status...'),
    { timeout: 5000 }
  );
  await page.waitForFunction(
    () => document.body.innerText.includes('Checking 9 callers across repository...'),
    { timeout: 8000 }
  );
  await page.waitForFunction(() => document.body.innerText.includes('chargeCustomer'), { timeout: 10000 });
  assert.ok(pollRequests.length - pollsBeforeDrop >= 2, 'Expected polling recovery to call /api/jobs/');
  console.log('[4/5] PASS Dropped SSE stream recovered via polling with intermediate progress visible');

  // ── Test 5: SSE error event + "Try again" refreshes & recovers ──────────────
  mockMode = 'sse_error';
  const pollsBeforeErr = pollRequests.length;
  const reqsBeforeErr = requests.length;
  await page.getByRole('button', { name: /Detect Breaking Changes/i }).click();

  await page.waitForFunction(
    () => document.body.innerText.includes('Breaking change analyzer failed upstream'),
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
      document.body.innerText.includes('Partial breaking-change scan') &&
      document.body.innerText.includes('partial caller scan'),
    { timeout: 10000 }
  );

  assert.equal(requests.length, reqsBeforeErr + 2, 'Clicking "Try again" must trigger a fresh scan request');

  assert.equal(pageErrors.length, 0, `Unexpected uncaught pageErrors: ${pageErrors.join('; ')}`);
  console.log(`[5/5] PASS SSE error + "Try again" + partial banner recovery (pageErrors=0, consoleErrors=${consoleErrors.length})`);
  console.log(`PASS scripts/e2e-breaking-change.mjs (${BASE_URL}): all 5 E2E checks green, pageErrors=0.`);
} finally {
  await browser.close();
}
