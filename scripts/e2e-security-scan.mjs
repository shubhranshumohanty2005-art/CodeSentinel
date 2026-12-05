#!/usr/bin/env node
/**
 * Playwright mocked E2E verification for the Security Scanner (/security-scan).
 *
 * Verifies:
 *  1. Consent validation: leaving consent unchecked and clicking "Scan PR" displays an inline
 *     role="alert" error, sets aria-invalid="true", and sends ZERO requests to /api/security-scan/.
 *  2. Masked findings + dependency CVE + Post-to-GitHub default OFF: ticking consent and scanning
 *     renders severity badges, file/line, masked secret preview (AKIA******XY) with zero raw secret
 *     text in the DOM, eval(user_input) risky pattern, lodash 4.17.20 CVE (fixed 4.17.21), riskScore
 *     85, verdict Block, "Copy report" button, and "Post to GitHub" disabled by default.
 *  3. 429 daily cap / rate-limit UI: 429 with retry_after: 120 renders friendly "2 minutes" notice.
 *  4. AI-unavailable & OSV-unavailable fallback: 200 with aiStatus='unavailable' and
 *     dependencyStatus='unavailable' renders both friendly banners plus deterministic pattern findings
 *     with zero uncaught page errors.
 *
 * Usage:
 *   node scripts/e2e-security-scan.mjs --url http://localhost:5173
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
const UID = 'e2e-security-scan-uid';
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
    name: 'E2E Security Tester',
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
    displayName: 'E2E Security Tester',
    providerData: [
      { providerId: 'github.com', uid: '54321', displayName: 'E2E Security Tester', email: `${uid}@example.com` },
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
          users: [{ localId: UID, email: `${UID}@example.com`, emailVerified: true, displayName: 'E2E Security Tester' }],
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
  const scanRequests = [];
  const postToGithubRequests = [];
  const pollRequests = [];
  let dropPollCount = 0;
  let findingsReportSnapshot = null;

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
            job: { status: 'running', percent: 75, message: 'Scanning 18 of 24 changed files...' },
          }),
        });
      }
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          job: { status: 'done', report: findingsReportSnapshot },
        }),
      });
    }

    if (url.includes('/api/security-scan/post-to-github/')) {
      postToGithubRequests.push(req.postDataJSON?.() || {});
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ ok: true, posted: true }),
      });
    }

    if (url.includes('/api/security-scan/')) {
      let body = {};
      try {
        body = req.postDataJSON?.() || {};
      } catch {
        body = {};
      }
      scanRequests.push({ url, body, mode: mockMode });

      if (mockMode === 'rate_limit') {
        return route.fulfill({
          status: 429,
          headers: { 'Retry-After': '120' },
          contentType: 'application/json',
          body: JSON.stringify({
            error: 'Daily security scan limit reached.',
            code: 'RATE_LIMITED',
            retry_after: 120,
          }),
        });
      }

      const wantsSse =
        url.includes('stream=true') || (req.headers()['accept'] || '').includes('text/event-stream');

      const report =
        mockMode === 'fallback'
          ? {
              pr_number: 12,
              filesAnalyzed: 1,
              riskScore: 45,
              verdict: 'Warn',
              summary: '',
              aiProvider: null,
              aiStatus: 'unavailable',
              aiMessage: 'AI summary is temporarily unavailable. Showing deterministic rule-based findings.',
              dependencyStatus: 'unavailable',
              dependencyMessage: 'Dependency check unavailable (OSV.dev unreachable).',
              secrets: [],
              patterns: [
                {
                  id: 'pat-fallback-1',
                  rule: 'py-subprocess-shell',
                  title: 'Subprocess shell=True',
                  severity: 'high',
                  file: 'app/runner.py',
                  line: 42,
                  snippet: 'subprocess.run(cmd, shell=True)',
                  code: 'subprocess.run(cmd, shell=True)',
                  message: 'Avoid shell=True when passing dynamic commands.',
                },
              ],
              dependencies: [],
            }
          : {
              pr_number: 12,
              filesAnalyzed: 3,
              riskScore: 85,
              verdict: 'Block',
              summary: 'Critical hardcoded secret, high-risk eval() pattern, and vulnerable lodash dependency detected.',
              aiProvider: 'nvidia',
              aiStatus: 'ok',
              dependencyStatus: 'ok',
              partial: mockMode === 'partial',
              partialMessage:
                mockMode === 'partial'
                  ? 'Diff exceeded 50 changed files; scanned the first 50 files only.'
                  : '',
              secrets: [
                {
                  id: 'sec-1',
                  rule: 'AWS Access Key ID',
                  type: 'aws_access_key',
                  severity: 'critical',
                  file: 'src/config.js',
                  line: 14,
                  maskedPreview: 'AKIA******XY',
                  preview: 'AKIA******XY',
                  message: 'Hardcoded AWS access key detected in added diff line.',
                },
              ],
              patterns: [
                {
                  id: 'pat-1',
                  rule: 'js-eval',
                  title: 'Dynamic eval() execution',
                  severity: 'high',
                  file: 'src/utils/parser.js',
                  line: 27,
                  snippet: 'eval(user_input)',
                  code: 'eval(user_input)',
                  message: 'Avoid eval() on untrusted input.',
                },
              ],
              dependencies: [
                {
                  id: 'GHSA-35jh-r3h4-6jhm',
                  cve: 'CVE-2020-8203',
                  aliases: ['CVE-2020-8203'],
                  package: 'lodash',
                  name: 'lodash',
                  ecosystem: 'npm',
                  version: '4.17.20',
                  installedVersion: '4.17.20',
                  fixedVersion: '4.17.21',
                  fixed_version: '4.17.21',
                  severity: 'high',
                  file: 'package.json',
                  summary: 'Prototype Pollution in lodash',
                },
              ],
            };

      const jobId = `sec-scan-${scanRequests.length}`;
      if (mockMode === 'findings') {
        findingsReportSnapshot = report;
      }
      const payload = { job_id: jobId, report, cached: false };
      if (wantsSse && mockMode === 'sse_drop') {
        const sse =
          `event: progress\ndata: ${JSON.stringify({ job_id: jobId, status: 'running', percent: 35, message: 'Fetching PR diff...' })}\n\n`;
        return route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
      }
      if (wantsSse && mockMode === 'sse_error') {
        const sse = [
          `event: progress\ndata: ${JSON.stringify({ job_id: jobId, status: 'running', percent: 25, message: 'Fetching PR diff...' })}`,
          `event: error\ndata: ${JSON.stringify({ error: 'Security scanner upstream error', status_code: 502, code: 'UPSTREAM_ERROR' })}`,
        ].join('\n\n') + '\n\n';
        return route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
      }
      if (wantsSse) {
        const sse = [
          'event: progress\ndata: ' + JSON.stringify({ job_id: jobId, status: 'running', percent: 55, message: 'Scanning PR diff...' }),
          'event: result\ndata: ' + JSON.stringify(payload),
        ].join('\n\n') + '\n\n';
        return route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
      }
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(payload) });
    }

    return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
  });

  // ── Test 1: Consent validation ──────────────────────────────────────────────
  await page.goto(`${BASE_URL}/security-scan`, { waitUntil: 'networkidle', timeout: 30000 });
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
  const prInput = page.locator('#pr-number-input, input[inputmode="numeric"], input[type="number"]').first();

  // Check zero console/page errors on clean initial load + invalid PR number inline alert
  assert.equal(consoleErrors.length, 0, `Expected 0 console errors on initial load, got: ${consoleErrors.join('; ')}`);
  await prInput.fill('0');
  await page.getByRole('button', { name: /Scan PR/i }).click();
  const invalidAlerts = await page.locator('[role="alert"]').allInnerTexts();
  assert.ok(
    invalidAlerts.some((t) => /valid|positive|pr number/i.test(t)),
    `Expected inline PR validation role="alert" for PR 0, got: ${JSON.stringify(invalidAlerts)}`
  );
  assert.equal(scanRequests.length, 0, 'Must send ZERO requests for invalid PR number 0');

  await prInput.fill('12');

  await page.getByRole('button', { name: /Scan PR/i }).click();

  const alertsText = await page.locator('[role="alert"]').allInnerTexts();
  assert.ok(
    alertsText.some((t) => /consent/i.test(t)),
    `Expected inline consent role="alert", got: ${JSON.stringify(alertsText)}`
  );
  const ariaInvalid = await page.locator('[data-testid="ai-consent-checkbox"]').getAttribute('aria-invalid');
  assert.equal(ariaInvalid, 'true', 'Consent checkbox must set aria-invalid="true" when unchecked on submit');
  assert.equal(scanRequests.length, 0, 'Must send ZERO requests to /api/security-scan/ when consent is unchecked');
  console.log('[1/4] PASS Consent validation (inline alert, aria-invalid="true", 0 network requests)');

  // ── Test 2: Masked findings + dependency CVE + Post-to-GitHub default OFF ──
  mockMode = 'findings';
  await page.check('[data-testid="ai-consent-checkbox"]');
  await page.getByRole('button', { name: /Scan PR/i }).click();

  await page.waitForFunction(() => document.body.innerText.includes('AKIA******XY'), { timeout: 10000 });
  assert.equal(scanRequests.length, 1, 'Expected 1 request to /api/security-scan/ after checking consent');

  const findingsText = await page.evaluate(() => document.body.innerText);
  assert.ok(findingsText.includes('AKIA******XY'), 'Masked secret preview AKIA******XY must render');
  assert.ok(!findingsText.includes(FAKE_RAW_SECRET), 'Raw secret must NEVER appear in the DOM');
  assert.ok(/critical/i.test(findingsText) && /high/i.test(findingsText), 'Severity badges (critical/high) must render');
  assert.ok(findingsText.includes('src/config.js') && findingsText.includes('14'), 'Secret file and line must render');
  assert.ok(
    findingsText.includes('src/utils/parser.js') && findingsText.includes('27') && findingsText.includes('eval(user_input)'),
    'Risky code pattern file, line, and eval(user_input) snippet must render'
  );
  assert.ok(
    findingsText.includes('lodash') &&
      findingsText.includes('4.17.20') &&
      findingsText.includes('4.17.21') &&
      (findingsText.includes('GHSA-35jh-r3h4-6jhm') || findingsText.includes('CVE-2020-8203')),
    'Dependency CVE details (lodash 4.17.20, GHSA/CVE, fixed 4.17.21) must render'
  );
  assert.ok(findingsText.includes('85') && /Block/i.test(findingsText), 'Risk score 85 and Block verdict must render');

  const copyBtn = page.getByRole('button', { name: /Copy report/i });
  await copyBtn.waitFor({ state: 'visible', timeout: 5000 });
  await copyBtn.click();
  await page.getByRole('button', { name: /Copied report/i }).waitFor({ state: 'visible', timeout: 5000 });
  const copiedTexts = await page.evaluate(() => window.__copiedTexts);
  assert.equal(copiedTexts.length, 1, 'Copy report must write markdown to clipboard');
  assert.ok(copiedTexts[0].includes('AKIA******XY'), 'Copied report must contain masked secret preview');
  assert.ok(!copiedTexts[0].includes(FAKE_RAW_SECRET), 'Copied report must NEVER contain raw secret');

  // Check responsive 390px mobile layout (no horizontal overflow)
  await page.setViewportSize({ width: 390, height: 844 });
  const mobileOverflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
  assert.equal(mobileOverflow, false, 'SecurityScan results must not overflow horizontally at 390px viewport');
  await page.setViewportSize({ width: 1280, height: 720 });

  const postBtn = page.getByRole('button', { name: /Post to GitHub/i });
  await postBtn.waitFor({ state: 'visible', timeout: 5000 });
  assert.equal(await postBtn.isDisabled(), true, '"Post to GitHub" button must start disabled behind opt-in toggle');

  const postToggle = page.getByLabel(/Enable posting masked report to GitHub PR/i);
  assert.equal(await postToggle.isChecked(), false, 'Post-to-GitHub opt-in toggle must default to OFF');
  assert.equal(postToGithubRequests.length, 0, 'Must not post to GitHub automatically');
  console.log('[2/4] PASS Masked findings + dependency CVE + Post-to-GitHub default OFF');

  // ── Test 3: 429 daily cap / rate-limit UI ──────────────────────────────────
  mockMode = 'rate_limit';
  await page.getByRole('button', { name: /Scan PR/i }).click();
  await page.waitForFunction(
    () => /2 minutes/i.test(document.body.innerText) && /limit|rate/i.test(document.body.innerText),
    { timeout: 10000 }
  );
  console.log('[3/4] PASS 429 rate-limit UI (friendly 2 minutes notice)');

  // ── Test 4: AI-unavailable & OSV-unavailable fallback ──────────────────────
  mockMode = 'fallback';
  await page.getByRole('button', { name: /Scan PR/i }).click();
  await page.waitForFunction(
    () =>
      document.body.innerText.includes('AI summary is temporarily unavailable') &&
      document.body.innerText.includes('Dependency check unavailable') &&
      document.body.innerText.includes('subprocess.run(cmd, shell=True)'),
    { timeout: 10000 }
  );
  const fallbackText = await page.evaluate(() => document.body.innerText);
  assert.ok(
    fallbackText.includes('app/runner.py') && fallbackText.includes('42'),
    'Deterministic rule-based finding file and line must render during AI/OSV outage'
  );
  assert.equal(pageErrors.length, 0, `Unexpected uncaught pageErrors: ${pageErrors.join('; ')}`);
  console.log(`[4/6] PASS AI-unavailable & OSV-unavailable fallback`);

  // ── Test 5: Dropped SSE stream -> intermediate progress + polling recovery ──
  mockMode = 'sse_drop';
  dropPollCount = 0;
  const pollsBeforeDrop = pollRequests.length;
  await page.getByRole('button', { name: /Scan PR/i }).click();

  await page.waitForFunction(
    () => document.body.innerText.includes('Connection interrupted, checking job status...'),
    { timeout: 5000 }
  );
  await page.waitForFunction(
    () => document.body.innerText.includes('Scanning 18 of 24 changed files...'),
    { timeout: 8000 }
  );
  await page.waitForFunction(() => document.body.innerText.includes('AKIA******XY'), { timeout: 10000 });
  assert.ok(pollRequests.length - pollsBeforeDrop >= 2, 'Expected polling recovery to call /api/jobs/');
  console.log('[5/6] PASS Dropped SSE stream recovered via polling with intermediate progress visible');

  // ── Test 6: SSE error event + "Try again" refreshes & recovers ──────────────
  mockMode = 'sse_error';
  const pollsBeforeErr = pollRequests.length;
  const reqsBeforeErr = scanRequests.length;
  await page.getByRole('button', { name: /Scan PR/i }).click();

  await page.waitForFunction(
    () => document.body.innerText.includes('Security scanner upstream error'),
    { timeout: 10000 }
  );
  assert.equal(pollRequests.length, pollsBeforeErr, 'Must NOT poll /api/jobs/ when SSE emits event: error');

  mockMode = 'findings';
  const cookieAccept = page.locator('[aria-label="Cookie consent"] button', { hasText: /Accept all/i });
  if (await cookieAccept.isVisible().catch(() => false)) {
    await cookieAccept.click();
  }
  await page.getByRole('button', { name: /Try again/i }).click();
  await page.waitForFunction(() => document.body.innerText.includes('AKIA******XY'), { timeout: 10000 });
  assert.equal(scanRequests.length, reqsBeforeErr + 2, 'Clicking "Try again" must trigger a fresh scan request');

  // ── Test 7: Partial scan banner when backend truncates large PR ──────────────
  mockMode = 'partial';
  await page.getByRole('button', { name: /Scan PR/i }).click();
  await page.waitForFunction(
    () =>
      document.body.innerText.includes('Partial security scan') &&
      document.body.innerText.includes('scanned the first 50 files only'),
    { timeout: 10000 }
  );

  assert.equal(pageErrors.length, 0, `Unexpected uncaught pageErrors: ${pageErrors.join('; ')}`);
  console.log(`[7/7] PASS Partial banner, SSE error + "Try again" recovery (pageErrors=0, consoleErrors=${consoleErrors.length})`);
  console.log(`PASS scripts/e2e-security-scan.mjs (${BASE_URL}): all 7 E2E tests green, pageErrors=0.`);
} finally {
  await browser.close();
}
