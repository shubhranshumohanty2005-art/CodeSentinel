#!/usr/bin/env node
/**
 * Playwright mocked E2E verification for Dependency Health Report (/dependency-health).
 *
 * Verifies:
 *  1. Consent validation: leaving consent unchecked and clicking "Check Dependencies" displays an
 *     inline role="alert" error, sets aria-invalid="true", and sends ZERO requests to /api/dep-health/.
 *  2. Checked consent + mocked report: renders healthScore (62), grade (C), summary counts,
 *     vulnerable lodash (4.17.20 -> 4.17.21), major bump warning, possiblyUnmaintained, deprecated,
 *     unknown license, aiSummary.topActions, dependency table, and "Copy report" button cleanly.
 *  3. 429 rate-limit UI (retry_after: 120 -> "2 minutes") and AI-unavailable fallback
 *     (200 with aiStatus: 'unavailable' -> deterministic table + friendly AI fallback banner)
 *     with zero uncaught page errors.
 *
 * Usage:
 *   node scripts/e2e-dep-health.mjs --url http://localhost:5173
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
const UID = 'e2e-dep-health-uid';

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
    name: 'E2E Dep Health Tester',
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
    displayName: 'E2E Dep Health Tester',
    providerData: [
      { providerId: 'github.com', uid: '54322', displayName: 'E2E Dep Health Tester', email: `${uid}@example.com` },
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
  const packages = [
    {
      id: 'dep-lodash',
      name: 'lodash',
      package: 'lodash',
      ecosystem: 'npm',
      manifest: 'package.json',
      file: 'package.json',
      currentVersion: '4.17.20',
      installedVersion: '4.17.20',
      latestVersion: '4.17.21',
      fixedVersion: '4.17.21',
      updateType: 'patch',
      outdated: true,
      vulnerable: true,
      vulnerabilities: [
        {
          id: 'GHSA-35jh-r3h4-6jhm',
          cve: 'CVE-2020-8203',
          severity: 'high',
          fixedVersion: '4.17.21',
          summary: 'Prototype Pollution in lodash',
        },
      ],
      vulnerabilityCount: 1,
      deprecated: false,
      possiblyUnmaintained: false,
      license: 'MIT',
      licenseRisk: 'ok',
      status: 'vulnerable',
      severity: 'high',
      lastPublishedAt: '2021-02-20T00:00:00Z',
    },
    {
      id: 'dep-react',
      name: 'react',
      package: 'react',
      ecosystem: 'npm',
      manifest: 'package.json',
      file: 'package.json',
      currentVersion: '17.0.2',
      installedVersion: '17.0.2',
      latestVersion: '19.0.0',
      updateType: 'major',
      majorBump: true,
      outdated: true,
      vulnerable: false,
      vulnerabilities: [],
      vulnerabilityCount: 0,
      deprecated: false,
      possiblyUnmaintained: false,
      license: 'MIT',
      licenseRisk: 'ok',
      status: 'major_outdated',
      severity: 'medium',
      warning: 'Major version upgrade available (17.0.2 -> 19.0.0); review breaking changes.',
      lastPublishedAt: '2024-12-05T00:00:00Z',
    },
    {
      id: 'dep-moment',
      name: 'moment',
      package: 'moment',
      ecosystem: 'npm',
      manifest: 'package.json',
      file: 'package.json',
      currentVersion: '2.29.4',
      installedVersion: '2.29.4',
      latestVersion: '2.30.1',
      updateType: 'minor',
      outdated: true,
      vulnerable: false,
      vulnerabilities: [],
      vulnerabilityCount: 0,
      deprecated: false,
      possiblyUnmaintained: true,
      license: 'MIT',
      licenseRisk: 'ok',
      status: 'unmaintained',
      severity: 'medium',
      warning: 'No recent upstream releases; possibly unmaintained.',
      lastPublishedAt: '2022-07-06T00:00:00Z',
    },
    {
      id: 'dep-request',
      name: 'request',
      package: 'request',
      ecosystem: 'npm',
      manifest: 'package.json',
      file: 'package.json',
      currentVersion: '2.88.2',
      installedVersion: '2.88.2',
      latestVersion: '2.88.2',
      updateType: 'none',
      outdated: false,
      vulnerable: false,
      vulnerabilities: [],
      vulnerabilityCount: 0,
      deprecated: true,
      deprecationMessage: 'request has been deprecated upstream.',
      possiblyUnmaintained: true,
      license: 'Apache-2.0',
      licenseRisk: 'ok',
      status: 'deprecated',
      severity: 'high',
      lastPublishedAt: '2020-02-11T00:00:00Z',
    },
    {
      id: 'dep-internal-helper',
      name: 'obscure-helper',
      package: 'obscure-helper',
      ecosystem: 'PyPI',
      manifest: 'requirements.txt',
      file: 'requirements.txt',
      currentVersion: '1.0.0',
      installedVersion: '1.0.0',
      latestVersion: '1.0.0',
      updateType: 'none',
      outdated: false,
      vulnerable: false,
      vulnerabilities: [],
      vulnerabilityCount: 0,
      deprecated: false,
      possiblyUnmaintained: false,
      license: 'Unknown',
      licenseRisk: 'unknown',
      unknownLicense: true,
      status: 'unknown_license',
      severity: 'low',
      lastPublishedAt: '2024-01-10T00:00:00Z',
    },
  ];

  return {
    repo: 'octo/demo-repo',
    healthScore: 62,
    score: 62,
    grade: 'C',
    manifestsScanned: 2,
    counts: {
      total: 5,
      totalPackages: 5,
      vulnerable: 1,
      outdated: 3,
      majorOutdated: 1,
      deprecated: 1,
      possiblyUnmaintained: 2,
      unknownLicense: 1,
    },
    totalPackages: 5,
    vulnerableCount: 1,
    outdatedCount: 3,
    majorOutdatedCount: 1,
    deprecatedCount: 1,
    possiblyUnmaintainedCount: 2,
    unknownLicenseCount: 1,
    packages,
    dependencies: packages,
    aiStatus: aiUnavailable ? 'unavailable' : 'ok',
    aiProvider: aiUnavailable ? null : 'nvidia',
    aiMessage: aiUnavailable
      ? 'AI prioritization summary is temporarily unavailable. Showing deterministic registry and OSV.dev findings.'
      : '',
    aiSummary: aiUnavailable
      ? null
      : {
          overview: 'Upgrade lodash to 4.17.21 for CVE-2020-8203, replace deprecated request, and plan React 19 migration.',
          topActions: [
            'Upgrade lodash from 4.17.20 to 4.17.21 to fix GHSA-35jh-r3h4-6jhm (CVE-2020-8203).',
            'Replace deprecated npm package request (2.88.2) with undici or fetch.',
            'Audit obscure-helper license before production distribution.',
          ],
        },
    scanDurationMs: 420,
  };
}

const browser = await chromium.launch();
try {
  const apiKey = readApiKey();
  const contextOptions = STORAGE_STATE ? { storageState: STORAGE_STATE } : {};
  const context = await browser.newContext(contextOptions);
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
          users: [{ localId: UID, email: `${UID}@example.com`, emailVerified: true, displayName: 'E2E Dep Health Tester' }],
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
            job: { status: 'running', percent: 75, message: 'Checking 40 of 150 packages...' },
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

    if (url.includes('/api/dep-health/')) {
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
            error: 'Daily dependency health check limit reached.',
            code: 'RATE_LIMITED',
            retry_after: 120,
          }),
        });
      }

      const wantsSse =
        url.includes('stream=true') || (req.headers()['accept'] || '').includes('text/event-stream');
      const jobId = `dep-health-${requests.length}`;

      if (wantsSse && mockMode === 'sse_drop') {
        const sse =
          `event: progress\ndata: ${JSON.stringify({ job_id: jobId, status: 'running', percent: 35, message: 'Finding manifests...' })}\n\n`;
        return route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
      }

      if (wantsSse && mockMode === 'sse_error') {
        const sse =
          [
            `event: progress\ndata: ${JSON.stringify({ job_id: jobId, status: 'running', percent: 25, message: 'Finding manifests...' })}`,
            `event: error\ndata: ${JSON.stringify({ error: 'Upstream registry timed out', status_code: 502, code: 'UPSTREAM_ERROR' })}`,
          ].join('\n\n') + '\n\n';
        return route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
      }

      const report = buildMockReport(mockMode === 'ai_unavailable');
      const payload = { job_id: jobId, report, cached: false };

      if (wantsSse) {
        const sse =
          [
            `event: progress\ndata: ${JSON.stringify({ job_id: jobId, status: 'running', percent: 55, message: 'Checking OSV.dev, npm, and PyPI...' })}`,
            `event: result\ndata: ${JSON.stringify(payload)}`,
          ].join('\n\n') + '\n\n';
        return route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
      }
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(payload) });
    }

    return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
  });

  // ── Test 1: Unchecked consent validation ────────────────────────────────────
  await page.goto(`${BASE_URL}/dependency-health`, { waitUntil: 'networkidle', timeout: 30000 });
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
  await page.getByRole('button', { name: /Check Dependencies/i }).click();

  const alertsText = await page.locator('[role="alert"]').allInnerTexts();
  assert.ok(
    alertsText.some((t) => /consent/i.test(t)),
    `Expected inline consent role="alert", got: ${JSON.stringify(alertsText)}`
  );
  const ariaInvalid = await page.locator('[data-testid="ai-consent-checkbox"]').getAttribute('aria-invalid');
  assert.equal(ariaInvalid, 'true', 'Consent checkbox must set aria-invalid="true" when unchecked on submit');
  assert.equal(requests.length, 0, 'Must send ZERO requests to /api/dep-health/ when consent is unchecked');
  console.log('[1/3] PASS Consent validation (role="alert", aria-invalid="true", 0 network requests)');

  // ── Test 2: Checked consent -> score, grade, table, actions, Copy report ────
  mockMode = 'findings';
  await page.check('[data-testid="ai-consent-checkbox"]');
  await page.getByRole('button', { name: /Check Dependencies/i }).click();

  await page.waitForFunction(() => document.body.innerText.includes('lodash'), { timeout: 10000 });
  assert.equal(requests.length, 1, 'Expected 1 request to /api/dep-health/ after checking consent');

  const bodyText = await page.evaluate(() => document.body.innerText);
  assert.ok(bodyText.includes('62'), 'Health score 62 must render');
  assert.ok(/\bC\b/.test(bodyText), 'Health grade C must render');
  assert.ok(
    bodyText.includes('lodash') && bodyText.includes('4.17.20') && bodyText.includes('4.17.21'),
    'Vulnerable lodash 4.17.20 -> 4.17.21 must render'
  );
  assert.ok(/major/i.test(bodyText) && bodyText.includes('react'), 'Major bump warning for react must render');
  assert.ok(bodyText.includes('moment') && /unmaintained/i.test(bodyText), 'Possibly unmaintained package must render');
  assert.ok(bodyText.includes('request') && /deprecated/i.test(bodyText), 'Deprecated package must render');
  assert.ok(bodyText.includes('obscure-helper') && /unknown/i.test(bodyText), 'Unknown license package must render');
  assert.ok(
    bodyText.includes('GHSA-35jh-r3h4-6jhm') || bodyText.includes('CVE-2020-8203') || bodyText.includes('Upgrade lodash'),
    'aiSummary.topActions / CVE remediation must render'
  );

  const copyBtn = page.getByRole('button', { name: /Copy report/i });
  await copyBtn.waitFor({ state: 'visible', timeout: 5000 });
  console.log('[2/3] PASS Dependency health report (score 62, grade C, findings table, topActions, Copy report)');

  // ── Test 3: 429 rate-limit UI & AI-unavailable fallback ─────────────────────
  mockMode = 'rate_limit';
  await page.getByRole('button', { name: /Check Dependencies/i }).click();
  await page.waitForFunction(
    () => /2 minutes/i.test(document.body.innerText) && /limit|rate/i.test(document.body.innerText),
    { timeout: 10000 }
  );

  mockMode = 'ai_unavailable';
  await page.getByRole('button', { name: /Check Dependencies/i }).click();
  await page.waitForFunction(
    () =>
      /unavailable/i.test(document.body.innerText) &&
      document.body.innerText.includes('lodash') &&
      document.body.innerText.includes('4.17.20'),
    { timeout: 10000 }
  );

  assert.equal(pageErrors.length, 0, `Unexpected uncaught pageErrors: ${pageErrors.join('; ')}`);
  console.log(`[3/5] PASS 429 rate-limit ("2 minutes") + AI-unavailable fallback`);

  // ── Test 4: Dropped SSE stream -> intermediate progress + polling recovery ──
  mockMode = 'sse_drop';
  dropPollCount = 0;
  const pollsBeforeDrop = pollRequests.length;
  await page.getByRole('button', { name: /Check Dependencies/i }).click();

  await page.waitForFunction(
    () => document.body.innerText.includes('Connection interrupted, checking job status...'),
    { timeout: 5000 }
  );
  await page.waitForFunction(
    () => document.body.innerText.includes('Checking 40 of 150 packages...'),
    { timeout: 8000 }
  );
  await page.waitForFunction(() => document.body.innerText.includes('lodash'), { timeout: 10000 });
  assert.ok(pollRequests.length - pollsBeforeDrop >= 2, 'Expected polling recovery to call /api/jobs/');
  console.log('[4/5] PASS Dropped SSE stream recovered via polling with intermediate progress visible');

  // ── Test 5: SSE error event + "Try again" refreshes & recovers ──────────────
  mockMode = 'sse_error';
  const pollsBeforeErr = pollRequests.length;
  const reqsBeforeErr = requests.length;
  await page.getByRole('button', { name: /Check Dependencies/i }).click();

  await page.waitForFunction(
    () => document.body.innerText.includes('Upstream registry timed out'),
    { timeout: 10000 }
  );
  assert.equal(pollRequests.length, pollsBeforeErr, 'Must NOT poll /api/jobs/ when SSE emits event: error');

  mockMode = 'findings';
  const cookieAccept = page.locator('[aria-label="Cookie consent"] button', { hasText: /Accept all/i });
  if (await cookieAccept.isVisible().catch(() => false)) {
    await cookieAccept.click();
  }
  await page.getByRole('button', { name: /Try again/i }).click();
  await page.waitForFunction(() => document.body.innerText.includes('lodash'), { timeout: 10000 });
  assert.equal(requests.length, reqsBeforeErr + 2, 'Clicking "Try again" must trigger a fresh scan request');

  assert.equal(pageErrors.length, 0, `Unexpected uncaught pageErrors: ${pageErrors.join('; ')}`);
  console.log(`[5/5] PASS SSE error + "Try again" recovery (pageErrors=0, consoleErrors=${consoleErrors.length})`);
  console.log(`PASS scripts/e2e-dep-health.mjs (${BASE_URL}): all 5 E2E checks green, pageErrors=0.`);
} finally {
  await browser.close();
}
