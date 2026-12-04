#!/usr/bin/env node
/**
 * Playwright Performance Audit for /dashboard and /pr-review
 *
 * Supports authenticated runs via Playwright `--storage-state <file>` (or
 * PW_STORAGE_STATE) or Firebase IndexedDB injection (`AUTH_TOKEN` + `--api-key`).
 * Measures First Paint, First Contentful Paint, and perf.js dropdown marks
 * across cold cache vs warm persisted localStorage cache, on Fast 3G & normal network.
 *
 * Usage:
 *   node scripts/playwright-perf.mjs --url https://code-sentinel-seven.vercel.app
 *   node scripts/playwright-perf.mjs --url https://code-sentinel-seven.vercel.app --storage-state auth.json --network both
 */

const args = process.argv.slice(2);
function getArg(name, fallback) {
  const idx = args.indexOf(name);
  return idx !== -1 && args[idx + 1] ? args[idx + 1] : fallback;
}

const BASE_URL = getArg('--url', process.env.FRONTEND_URL || 'http://localhost:5173');
const STORAGE_STATE = getArg('--storage-state', process.env.PW_STORAGE_STATE || '');
const NETWORK_MODE = getArg('--network', 'both'); // fast3g | normal | both
const AUTH_TOKEN = getArg('--firebase-token', process.env.AUTH_TOKEN || '').trim();
const API_KEY = getArg('--api-key', process.env.VITE_FIREBASE_API_KEY || '').trim();

let chromium;
try {
  ({ chromium } = await import('playwright'));
} catch {
  console.error('Playwright is not installed. Run:\n  npm install --no-save playwright && npx playwright install chromium');
  process.exit(1);
}

async function applyNetworkProfile(context, page, profile) {
  if (profile !== 'fast3g') return;
  const cdp = await context.newCDPSession(page);
  await cdp.send('Network.enable');
  await cdp.send('Network.emulateNetworkConditions', {
    offline: false,
    downloadThroughput: (1.6 * 1024 * 1024) / 8,
    uploadThroughput: (750 * 1024) / 8,
    latency: 150,
  });
}

function decodeJwtClaims(token) {
  try {
    const b64 = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
    const padded = b64 + '='.repeat((4 - (b64.length % 4)) % 4);
    return JSON.parse(Buffer.from(padded, 'base64').toString('utf8'));
  } catch {
    return null;
  }
}

async function seedFirebaseIndexedDb(context, token, apiKey) {
  if (!token || !apiKey) return;
  const claims = decodeJwtClaims(token);
  const uid = claims?.user_id || claims?.sub || 'bench-user';
  const expMs = (claims?.exp || Math.floor(Date.now() / 1000) + 3600) * 1000;
  const key = `firebase:authUser:${apiKey}:[DEFAULT]`;
  const nowStr = String(Date.now());
  const value = {
    uid,
    email: claims?.email || '',
    emailVerified: true,
    isAnonymous: false,
    displayName: claims?.name || 'Benchmark User',
    providerData: [{ providerId: 'github.com', uid: '12345', displayName: claims?.name || 'Benchmark User', email: claims?.email || '' }],
    createdAt: nowStr,
    lastLoginAt: nowStr,
    stsTokenManager: {
      accessToken: token,
      expirationTime: expMs,
      refreshToken: 'bench-refresh-placeholder',
    },
    apiKey,
    appName: '[DEFAULT]',
  };

  await context.addInitScript(({ key: k, value: v }) => {
    const req = indexedDB.open('firebaseLocalStorageDb', 1);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains('firebaseLocalStorage')) {
        db.createObjectStore('firebaseLocalStorage', { keyPath: 'fbase_key' });
      }
    };
    req.onsuccess = () => {
      const db = req.result;
      const tx = db.transaction('firebaseLocalStorage', 'readwrite');
      tx.objectStore('firebaseLocalStorage').put({ fbase_key: k, value: v });
    };
  }, { key, value });
}

async function measureVisit(context, path, profile, cacheLabel) {
  const page = await context.newPage();
  await applyNetworkProfile(context, page, profile);

  const requestedChunks = [];
  const navStart = performance.now();
  page.on('request', (req) => {
    const u = req.url();
    if (u.includes('/assets/') && u.endsWith('.js')) {
      requestedChunks.push({ file: u.split('/').pop(), t: Math.round(performance.now() - navStart) });
    }
  });

  await page.goto(`${BASE_URL}${path}`, { waitUntil: 'domcontentloaded' });
  // Wait briefly for auth resolution / dropdown mark if authenticated
  await page
    .waitForFunction(
      () =>
        performance
          .getEntriesByType('mark')
          .some((m) => m.name.endsWith('repos-dropdown-render')),
      undefined,
      { timeout: 10000 }
    )
    .catch(() => null);
  await page.waitForTimeout(400);

  const metrics = await page.evaluate(() => {
    const paints = performance.getEntriesByType('paint').reduce((acc, p) => {
      acc[p.name] = Math.round(p.startTime);
      return acc;
    }, {});
    const marks = performance.getEntriesByType('mark').map((m) => ({
      name: m.name,
      startTime: Math.round(m.startTime),
    }));
    const measures = performance.getEntriesByType('measure').map((m) => ({
      name: m.name,
      duration: Math.round(m.duration),
    }));
    return { paints, marks, measures, pathname: window.location.pathname };
  });

  const elapsedMs = Math.round(performance.now() - navStart);
  const fcp = metrics.paints['first-contentful-paint'] ?? Infinity;
  const beforeFcpChunks = requestedChunks.filter((c) => c.t <= fcp).map((c) => c.file);
  const forbiddenOnFirstPaint = beforeFcpChunks.filter((c) =>
    /BlackHoleBackground|three|markdown/i.test(c)
  );

  console.log(`\n=== ${path} [${profile} | ${cacheLabel}] (landed on ${metrics.pathname}, ${elapsedMs}ms) ===`);
  console.log('  Paints:', metrics.paints);
  console.log('  perf.js marks:', metrics.marks);
  console.log('  perf.js measures:', metrics.measures);
  console.log('  Loaded JS chunks:', requestedChunks.map((c) => c.file));
  console.log('  Forbidden heavy chunks before FCP:', forbiddenOnFirstPaint);

  await page.close();
}

const profiles = NETWORK_MODE === 'both' ? ['fast3g', 'normal'] : [NETWORK_MODE];
const browser = await chromium.launch({ headless: true });

try {
  for (const profile of profiles) {
    const contextOpts = STORAGE_STATE ? { storageState: STORAGE_STATE } : {};
    const context = await browser.newContext(contextOpts);
    if (!STORAGE_STATE && AUTH_TOKEN && API_KEY) {
      await seedFirebaseIndexedDb(context, AUTH_TOKEN, API_KEY);
    }

    // Cold localStorage cache visits
    await measureVisit(context, '/dashboard', profile, 'cold-cache');
    await measureVisit(context, '/pr-review', profile, 'cold-cache');

    // Warm persisted cache visits (second load in same context)
    await measureVisit(context, '/dashboard', profile, 'warm-cache');
    await measureVisit(context, '/pr-review', profile, 'warm-cache');

    await context.close();
  }
} finally {
  await browser.close();
}

