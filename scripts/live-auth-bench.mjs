#!/usr/bin/env node
/**
 * Authenticated live benchmark for CodeSentinel.
 * Reads the Firebase ID token from auth.json (never prints tokens) and benchmarks:
 *   - GET /api/auth/me/
 *   - GET /api/repos (first call + 15 warm calls, logging X-Cache-Status and Server-Timing)
 *   - GET /api/health?deep=true
 *
 * Usage:
 *   node scripts/live-auth-bench.mjs
 *   node scripts/live-auth-bench.mjs --url https://codesentinel-1-w52d.onrender.com/api --storage-state auth.json
 */
import fs from 'node:fs';

const args = process.argv.slice(2);
function getArg(name, fallback) {
  const idx = args.indexOf(name);
  return idx !== -1 && args[idx + 1] ? args[idx + 1] : fallback;
}

const BASE_URL = getArg('--url', process.env.API_URL || 'https://codesentinel-1-w52d.onrender.com/api').replace(/\/$/, '');
const STORAGE_STATE = getArg('--storage-state', 'auth.json');
const WARM_RUNS = Number(getArg('--runs', '15'));

function loadFirebaseToken() {
  if (process.env.AUTH_TOKEN) return process.env.AUTH_TOKEN.trim();
  if (!fs.existsSync(STORAGE_STATE)) {
    throw new Error(`Missing ${STORAGE_STATE}. Run node scripts/save-auth-state.mjs first.`);
  }
  const state = JSON.parse(fs.readFileSync(STORAGE_STATE, 'utf8'));
  for (const origin of state.origins || []) {
    for (const db of origin.indexedDB || []) {
      if (db.name !== 'firebaseLocalStorageDb') continue;
      for (const store of db.stores || db.objectStores || []) {
        for (const rec of store.records || []) {
          const val = rec?.value?.value || rec?.value;
          const tok = val?.stsTokenManager?.accessToken;
          if (tok) return tok;
        }
      }
    }
  }
  throw new Error(`No Firebase stsTokenManager.accessToken found in ${STORAGE_STATE}.`);
}

function percentile(sorted, p) {
  if (!sorted.length) return 0;
  const idx = Math.ceil((p / 100) * sorted.length) - 1;
  return sorted[Math.max(0, Math.min(sorted.length - 1, idx))];
}

async function hit(path, token) {
  const t0 = performance.now();
  const res = await fetch(`${BASE_URL}${path}`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  const body = await res.text();
  const ms = performance.now() - t0;
  return {
    status: res.status,
    ms,
    cacheStatus: res.headers.get('x-cache-status') || '-',
    serverTiming: res.headers.get('server-timing') || '-',
    bytes: body.length,
  };
}

const token = loadFirebaseToken();
console.log(`Live Auth Benchmark against ${BASE_URL} (token loaded cleanly from ${STORAGE_STATE}, not printed)`);

const me1 = await hit('/auth/me/', token);
const me2 = await hit('/auth/me/', token);
console.log(`\n/auth/me/ -> call1=${me1.ms.toFixed(1)}ms (${me1.status}) server-timing="${me1.serverTiming}"`);
console.log(`/auth/me/ -> call2=${me2.ms.toFixed(1)}ms (${me2.status}) server-timing="${me2.serverTiming}"`);

const repoSamples = [];
for (let i = 1; i <= WARM_RUNS; i += 1) {
  const r = await hit('/repos', token);
  repoSamples.push(r);
  console.log(
    `  /repos #${String(i).padStart(2, '0')} status=${r.status} time=${r.ms.toFixed(1)}ms x-cache=${r.cacheStatus} bytes=${r.bytes} server-timing="${r.serverTiming}"`
  );
}

const firstRepo = repoSamples[0];
const warmTimes = repoSamples.slice(1).map((x) => x.ms).sort((a, b) => a - b);
console.log(
  `\n/repos Summary -> first=${firstRepo.ms.toFixed(1)}ms (${firstRepo.cacheStatus}) | warm p50=${percentile(warmTimes, 50).toFixed(1)}ms | warm p95=${percentile(warmTimes, 95).toFixed(1)}ms`
);

const deep = await hit('/health?deep=true', token);
console.log(`/health?deep=true -> status=${deep.status} time=${deep.ms.toFixed(1)}ms server-timing="${deep.serverTiming}"`);
