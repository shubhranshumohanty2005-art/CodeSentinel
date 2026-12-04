#!/usr/bin/env node
/**
 * Concurrent load test harness for CodeSentinel Docker backend (50 and 200 concurrent users).
 * Simulates user journeys (status -> health -> repos -> pr-review analyze) and reports
 * throughput, p50/p95/max latencies, status code distribution, and non-expected errors.
 *
 * Usage:
 *   node scripts/loadtest.mjs --url http://localhost:8000/api --users 50 --rounds 3
 *   node scripts/loadtest.mjs --url http://localhost:8000/api --users 200 --rounds 2
 */

const args = process.argv.slice(2);
function getArg(name, fallback) {
  const idx = args.indexOf(name);
  return idx !== -1 && args[idx + 1] ? args[idx + 1] : fallback;
}

const BASE_URL = getArg('--url', 'http://localhost:8000/api').replace(/\/$/, '');
const USERS = Number(getArg('--users', '50'));
const ROUNDS = Number(getArg('--rounds', '3'));
const TOKEN = getArg('--token', process.env.AUTH_TOKEN || '').trim();

function percentile(sorted, p) {
  if (!sorted.length) return 0;
  const idx = Math.min(sorted.length - 1, Math.floor((p / 100) * sorted.length));
  return sorted[idx];
}

async function hit(path, opts = {}) {
  const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
  if (TOKEN) headers.Authorization = `Bearer ${TOKEN}`;
  const t0 = performance.now();
  try {
    const res = await fetch(`${BASE_URL}${path}`, {
      method: opts.method || 'GET',
      headers,
      body: opts.body ? JSON.stringify(opts.body) : undefined,
    });
    await res.arrayBuffer();
    return { status: res.status, ms: performance.now() - t0, err: null };
  } catch (err) {
    return { status: 0, ms: performance.now() - t0, err: err.message };
  }
}

async function runVirtualUser(userIndex) {
  const results = [];
  for (let r = 0; r < ROUNDS; r += 1) {
    results.push({ endpoint: 'GET /status', ...(await hit('/status')) });
    results.push({ endpoint: 'GET /repos', ...(await hit('/repos')) });
    results.push({
      endpoint: 'POST /pr-review/analyze/',
      ...(await hit('/pr-review/analyze/', {
        method: 'POST',
        body: { repo: 'octo/demo', pr_number: (userIndex % 5) + 1 },
      })),
    });
  }
  return results;
}

const tStart = performance.now();
const allBatches = await Promise.all(Array.from({ length: USERS }, (_, i) => runVirtualUser(i)));
const wallMs = performance.now() - tStart;
const flat = allBatches.flat();

const byEndpoint = {};
for (const item of flat) {
  if (!byEndpoint[item.endpoint]) byEndpoint[item.endpoint] = [];
  byEndpoint[item.endpoint].push(item);
}

console.log(`\n=== Load Test: ${USERS} concurrent users x ${ROUNDS} rounds (${flat.length} requests in ${(wallMs / 1000).toFixed(2)}s, ${(flat.length / (wallMs / 1000)).toFixed(1)} req/s) ===`);

let networkFailures = 0;
let server5xx = 0;
for (const [ep, items] of Object.entries(byEndpoint)) {
  const times = items.map((x) => x.ms).sort((a, b) => a - b);
  const statuses = {};
  for (const x of items) {
    statuses[x.status] = (statuses[x.status] || 0) + 1;
    if (x.status === 0) networkFailures += 1;
    if (x.status >= 500) server5xx += 1;
  }
  console.log(
    `  ${ep.padEnd(26)} n=${items.length} p50=${percentile(times, 50).toFixed(1)}ms p95=${percentile(times, 95).toFixed(1)}ms max=${times[times.length - 1].toFixed(1)}ms statuses=${JSON.stringify(statuses)}`
  );
}
console.log(`  Summary -> 5xx=${server5xx} network_errors=${networkFailures}`);
if (networkFailures > 0 || server5xx > 0) {
  process.exitCode = 1;
}
