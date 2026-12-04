#!/usr/bin/env node
/**
 * CodeSentinel API Benchmark Script
 *
 * Benchmarks /api/health and /api/repos against local Docker and/or live backend.
 * Prints Server-Timing and X-Cache-Status per call, plus p50 / p95 over N runs.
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
const TOKEN = getArg('--token', process.env.AUTH_TOKEN || '');

const targets = hasFlag('--both')
  ? [
      { label: 'local', base: LOCAL_URL },
      { label: 'live', base: LIVE_URL },
    ]
  : [{ label: 'target', base: getArg('--url', process.env.API_URL || LOCAL_URL) }];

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

for (const target of targets) {
  console.log(`\n##################################################`);
  console.log(`Target [${target.label}]: ${target.base}`);
  console.log(`##################################################`);

  await benchEndpoint('Health (lightweight)', `${target.base}/health`, {}, RUNS);

  if (TOKEN) {
    await benchEndpoint(
      'Repos (cold + warm)',
      `${target.base}/repos`,
      { Authorization: `Bearer ${TOKEN}` },
      RUNS
    );
  } else {
    console.log('\n[!] Skipping /api/repos benchmark: set AUTH_TOKEN=<firebase-id-token> to measure authenticated endpoints.');
  }
}
