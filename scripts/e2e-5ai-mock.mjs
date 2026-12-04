#!/usr/bin/env node
/**
 * Playwright mocked E2E verification for all 5 AI feature flows + consent + 429 handling.
 *
 * Usage:
 *   node scripts/e2e-5ai-mock.mjs --url http://localhost:5173
 *   node scripts/e2e-5ai-mock.mjs http://localhost:5173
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

const BASE_URL = resolveBaseUrl();

function readApiKey() {
  for (const file of ['.env', 'frontend/.env.production', 'frontend/.env']) {
    if (!fs.existsSync(file)) continue;
    const m = fs.readFileSync(file, 'utf8').match(/^VITE_FIREBASE_API_KEY=(.+)$/m);
    if (m) return m[1].trim().replace(/^['"]|['"]$/g, '');
  }
  return process.env.VITE_FIREBASE_API_KEY || 'test-api-key';
}

function makeFakeJwt(uid) {
  const b64 = (o) => Buffer.from(JSON.stringify(o)).toString('base64url');
  const now = Math.floor(Date.now() / 1000);
  return `${b64({ alg: 'RS256', typ: 'JWT' })}.${b64({
    user_id: uid, sub: uid, email: `${uid}@example.com`, name: 'Synthetic User', iat: now, exp: now + 3600,
  })}.sig`;
}

const apiKey = readApiKey();
const browser = await chromium.launch();
const context = await browser.newContext();
const page = await context.newPage();

const consoleErrors = [];
const pageErrors = [];
page.on('console', (m) => { if (m.type() === 'error') consoleErrors.push(m.text()); });
page.on('pageerror', (e) => pageErrors.push(String(e)));

const uid = 'synthetic-5ai-user';
const key = `firebase:authUser:${apiKey}:[DEFAULT]`;
const value = {
  uid,
  email: `${uid}@example.com`,
  emailVerified: true,
  isAnonymous: false,
  displayName: 'Synthetic User',
  providerData: [{ providerId: 'github.com', uid: '999', displayName: 'Synthetic User', email: `${uid}@example.com` }],
  createdAt: String(Date.now()),
  lastLoginAt: String(Date.now()),
  stsTokenManager: { accessToken: makeFakeJwt(uid), expirationTime: Date.now() + 3600_000, refreshToken: 'r' },
  apiKey,
  appName: '[DEFAULT]',
};

let prCalls = 0;
let docsCalls = 0;
let triageCalls = 0;
let testCalls = 0;
let healthCalls = 0;

await page.route('**/api/**', async (route) => {
  const url = route.request().url();
  if (url.includes('/api/repos')) {
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        repos: [{ id: 1, full_name: 'synthetic-owner/demo-repo', private: false, default_branch: 'main', connected: true }],
      }),
    });
  }
  if (url.includes('/api/pr-review/analyze/')) {
    prCalls++;
    const report = { pr_number: 1, filesAnalyzed: 2, riskScore: 25, summary: 'Cleaned token flow', comments: [], aiProvider: 'nvidia' };
    if (prCalls === 1) {
      const sse = [
        'event: progress\ndata: ' + JSON.stringify({ status: 'running', percent: 50, message: 'Analyzing PR diff...' }),
        'event: result\ndata: ' + JSON.stringify({ job_id: 'job-1', report, cached: false }),
      ].join('\n\n') + '\n\n';
      return route.fulfill({ status: 200, contentType: 'text/event-stream', body: sse });
    }
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ job_id: 'job-1', report, cached: true }) });
  }
  if (url.includes('/api/docs/generate/')) {
    docsCalls++;
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ job_id: 'job-2', result: { content: '# Demo Repo README\nGenerated cleanly.', aiProvider: 'gemini' } }),
    });
  }
  if (url.includes('/api/bug-triage/analyze/')) {
    triageCalls++;
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ job_id: 'job-3', report: { labels: ['bug'], severity: 'P1', likelyOwner: '@dev', reasoning: 'Null check missing', aiProvider: 'groq' } }),
    });
  }
  if (url.includes('/api/test-scaffolding/generate/')) {
    testCalls++;
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ job_id: 'job-4', result: { language: 'Python', testFramework: 'pytest', generatedTest: 'def test_ok():\n    assert True\n', aiProvider: 'nvidia' } }),
    });
  }
  if (url.includes('/api/agents/repo-health/run/')) {
    healthCalls++;
    if (healthCalls === 2) {
      return route.fulfill({
        status: 429,
        contentType: 'application/json',
        body: JSON.stringify({ error: 'All AI providers busy', code: 'AI_RATE_LIMITED', retry_after: 120 }),
      });
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ job_id: 'job-5', report: { openPRCount: 1, openIssueCount: 2, healthSummary: 'Repo health is good.', aiProvider: 'nvidia' } }),
    });
  }
  return route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
});

try {
  await page.goto(`${BASE_URL}/login`, { waitUntil: 'domcontentloaded' });
  await page.evaluate(({ key: k, value: v }) => new Promise((res, rej) => {
    const req = indexedDB.open('firebaseLocalStorageDb', 1);
    req.onupgradeneeded = () => {
      if (!req.result.objectStoreNames.contains('firebaseLocalStorage')) {
        req.result.createObjectStore('firebaseLocalStorage', { keyPath: 'fbase_key' });
      }
    };
    req.onsuccess = () => {
      const tx = req.result.transaction('firebaseLocalStorage', 'readwrite');
      tx.objectStore('firebaseLocalStorage').put({ fbase_key: k, value: v });
      tx.oncomplete = () => res();
      tx.onerror = () => rej(tx.error);
    };
    req.onerror = () => rej(req.error);
  }), { key, value });

  // 1. PR Review: unchecked consent -> role="alert" & 0 calls, then check -> run -> cached repeat
  await page.goto(`${BASE_URL}/pr-review`, { waitUntil: 'networkidle' });
  await page.locator('select').first().selectOption('synthetic-owner/demo-repo');
  await page.locator('#pr-number-input').fill('1');
  await page.getByRole('button', { name: /Analyze PR/i }).click();
  await page.locator('[role="alert"]').first().waitFor({ state: 'visible' });
  assert.equal(prCalls, 0);
  await page.locator('input[type="checkbox"]').check();
  await page.getByRole('button', { name: /Analyze PR/i }).click();
  await page.waitForFunction(() => document.body.innerText.includes('Cleaned token flow'));
  await page.getByRole('button', { name: /Analyze PR/i }).click();
  await page.waitForTimeout(300);
  assert.equal(prCalls, 2);
  console.log('[1/5] PASS PR Review (consent guard + submit + repeat)');

  // 2. Docs & Changelog (consent persists)
  await page.goto(`${BASE_URL}/docs`, { waitUntil: 'networkidle' });
  await page.locator('select').first().selectOption('synthetic-owner/demo-repo');
  await page.getByRole('button', { name: /Generate README|Generate Changelog|Generate/i }).click();
  await page.waitForFunction(() => document.body.innerText.includes('Generated cleanly.'));
  assert.equal(docsCalls, 1);
  console.log('[2/5] PASS Docs & Changelog');

  // 3. Bug Triage
  await page.goto(`${BASE_URL}/bug-triage`, { waitUntil: 'networkidle' });
  await page.locator('select').first().selectOption('synthetic-owner/demo-repo');
  await page.locator('#issue-number-input').fill('4');
  await page.getByRole('button', { name: /Triage Issue/i }).click();
  await page.waitForFunction(() => document.body.innerText.includes('Null check missing'));
  assert.equal(triageCalls, 1);
  console.log('[3/5] PASS Bug Triage');

  // 4. Test Generator
  await page.goto(`${BASE_URL}/test-scaffold`, { waitUntil: 'networkidle' });
  await page.locator('select').first().selectOption('synthetic-owner/demo-repo');
  await page.locator('#test-file-path-input').fill('app.py');
  await page.getByRole('button', { name: /Generate Tests/i }).click();
  await page.waitForFunction(() => document.body.innerText.includes('def test_ok()'));
  assert.equal(testCalls, 1);
  console.log('[4/5] PASS Test Generator');

  // 5. Repo Health Agent + 429 error state check
  await page.goto(`${BASE_URL}/dashboard`, { waitUntil: 'networkidle' });
  await page.locator('select').first().selectOption('synthetic-owner/demo-repo');
  await page.getByRole('button', { name: /Run Health Check/i }).click();
  await page.waitForFunction(() => document.body.innerText.includes('Repo health is good.'));
  await page.getByRole('button', { name: /Run Health Check/i }).click();
  await page.waitForFunction(() => /2 minutes|All AI providers busy/i.test(document.body.innerText));
  assert.equal(healthCalls, 2);
  console.log('[5/5] PASS Repo Health Agent (success + graceful 429 UI error)');

  assert.equal(pageErrors.length, 0, `pageErrors: ${pageErrors.join('; ')}`);
  console.log(`PASS 5/5 synthetic AI UI checks, pageErrors=0, consoleErrors=${consoleErrors.length}`);
} finally {
  await browser.close();
}
