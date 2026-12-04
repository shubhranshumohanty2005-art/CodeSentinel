#!/usr/bin/env node
/**
 * CodeSentinel API Benchmark Script
 *
 * Benchmarks /api/health and /api/repos against local Docker and/or live backend.
 * Prints Server-Timing and X-Cache-Status per call, plus p50 / p95 over N runs.
 * Checks Firebase ID token expiration and warns when within 5 minutes of expiry.
 *
 * Usage:
 *   node scripts/bench.mjs --url http://localhost:8000/api
 *   AUTH_TOKEN="<firebase-id-token>" node scripts/bench.mjs --url https://codesentinel-backend-nk87.onrender.com/api
 *   AUTH_TOKEN="<firebase-id-token>" node scripts/bench.mjs --both --runs 20
 */

const args = process.argv.slice(2);

function getArg(name, fallback) {
  const idx = args.indexOf(name);
  if (idx !== -1 && args[idx + 1]) return args[idx + 1];
  return fallback;
}

const hasFlag = (name) => args.includes(name);

const LOCAL_URL = 'http://localhost:8000/api';
const LIVE_URL = 'https://codesentinel-backend-nk87.onrender.com/api';
const RUNS = Number(getArg('--runs', '20'));
const TOKEN = getArg('--token', process.env.AUTH_TOKEN || '').trim();

const targets = hasFlag('--both')
  ? [
      { label: 'local', base: LOCAL_URL },
      { label: 'live', base: LIVE_URL },
    ]
  : [{ label: 'target', base: getArg('--url', process.env.API_URL || LOCAL_URL) }];

function checkTokenExpiry(token) {
  if (!token) return true;
  const parts = token.split('.');
  if (parts.length !== 3) {
    console.warn('[WARN] AUTH_TOKEN does not look like a JWT.');
    return true;
  }
  try {
    const b64 = parts[1].replace(/-/g, '+').replace(/_/g, '/');
    const padded = b64 + '='.repeat((4 - (b64.length % 4)) % 4);
    const payload = JSON.parse(Buffer.from(padded, 'base64').toString('utf8'));
    if (typeof payload.exp !== 'number') return true;

    const remainingSec = Math.floor(payload.exp - Date.now() / 1000);
    if (remainingSec <= 0) {
      console.error(
        `[ERROR] AUTH_TOKEN expired ${Math.abs(remainingSec)}s ago.\n` +
          '  Refresh in Chrome DevTools:\n' +
          '  1. Open https://code-sentinel-seven.vercel.app (signed in)\n' +
          '  2. DevTools > Application > IndexedDB > firebaseLocalStorageDb > stsTokenManager.accessToken\n' +
          '  3. Or run in Console: copy(await firebase.auth().currentUser.getIdToken(true))'
      );
      return false;
    }
    const mins = Math.floor(remainingSec / 60);
    const secs = remainingSec % 60;
    if (remainingSec < 300) {
      console.warn(
        `[WARN] AUTH_TOKEN expires in ${mins}m ${secs}s (< 5 minutes). Refresh soon to avoid mid-run 401s.`
      );
    } else {
      console.log(`[AUTH] Token valid for ${mins}m ${secs}s (uid=${payload.user_id || payload.sub || 'unknown'}).`);
    }
    return true;
  } catch {
    console.warn('[WARN] Could not decode AUTH_TOKEN payload.');
    return true;
  }
}

function percentile(sorted, p) {
  if (!sorted.length) return 0;
  const idx = Math.ceil((p / 100) * sorted.length) - 1;
  return sorted[Math.max(0, Math.min(sorted.length - 1, idx))];
}

async function measureOnce(url, headers = {}) {
  const t0 = performance.now();
  const res = await fetch(url, { headers });
  await res.text();
  const ms = performance.now() - t0;
  return {
    status: res.status,
    ms,
    serverTiming: res.headers.get('server-timing') || '-',
    cacheStatus: res.headers.get('x-cache-status') || '-',
  };
}

async function benchEndpoint(name, url, headers, runs) {
  console.log(`\n=== ${name}: ${url} (${runs} runs) ===`);
  const samples = [];
  for (let i = 1; i <= runs; i++) {
    try {
      const r = await measureOnce(url, headers);
      samples.push(r.ms);
      console.log(
        `  #${String(i).padStart(2, '0')} status=${r.status} time=${r.ms.toFixed(1)}ms x-cache=${r.cacheStatus} server-timing="${r.serverTiming}"`
      );
    } catch (err) {
      console.log(`  #${String(i).padStart(2, '0')} ERROR: ${err.message}`);
    }
  }
  if (!samples.length) {
    console.log('  No successful samples.');
    return;
  }
  const sorted = [...samples].sort((a, b) => a - b);
  const cold = samples[0];
  const warmSorted = samples.length > 1 ? [...samples.slice(1)].sort((a, b) => a - b) : sorted;
  console.log(
    `  Summary -> first(cold)=${cold.toFixed(1)}ms | warm p50=${percentile(warmSorted, 50).toFixed(1)}ms | warm p95=${percentile(warmSorted, 95).toFixed(1)}ms | min=${sorted[0].toFixed(1)}ms | max=${sorted[sorted.length - 1].toFixed(1)}ms`
  );
}

const tokenOk = checkTokenExpiry(TOKEN);

for (const target of targets) {
  console.log(`\n##################################################`);
  console.log(`Target [${target.label}]: ${target.base}`);
  console.log(`##################################################`);

  await benchEndpoint('Health (lightweight)', `${target.base}/health`, {}, RUNS);

  if (TOKEN && tokenOk) {
    await benchEndpoint(
      'Repos (cold + warm)',
      `${target.base}/repos`,
      { Authorization: `Bearer ${TOKEN}` },
      RUNS
    );
  } else if (!TOKEN) {
    console.log('\n[!] Skipping /api/repos benchmark: set AUTH_TOKEN=<firebase-id-token> to measure authenticated endpoints.');
  }
}
