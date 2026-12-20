#!/usr/bin/env node
// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

'use strict';

/**
 * Safe light load test for CodeSentinel public status & health endpoints (Node 20+, zero deps).
 *
 * Sends bounded concurrent requests to /api/status and /api/health ONLY (never hits AI or expensive endpoints).
 * Automatically stops if the unexpected error rate (HTTP >= 500 or network errors) exceeds MAX_ERROR_RATE (5%).
 * HTTP 429 responses are tracked separately because they prove rate limiting is working as expected.
 *
 * Usage:
 *   node scripts/load-test.js [baseUrl]
 *
 * Optional env vars:
 *   BASE_URL         Target API origin (default: https://codesentinel-1-w52d.onrender.com)
 *   CONCURRENCY      Concurrent workers (default: 20, max: 20)
 *   DURATION_SEC     Test duration in seconds (default: 30, max: 30)
 *   MAX_ERROR_RATE   Auto-stop threshold for 5xx/network errors (default: 0.05)
 */

const DEFAULT_BASE_URL = 'https://codesentinel-1-w52d.onrender.com';
const CONCURRENCY = Math.min(20, Math.max(1, Number(process.env.CONCURRENCY || 20)));
const DURATION_SEC = Math.min(30, Math.max(1, Number(process.env.DURATION_SEC || 30)));
const MAX_ERROR_RATE = Math.min(1, Math.max(0.01, Number(process.env.MAX_ERROR_RATE || 0.05)));
const REQ_TIMEOUT_MS = 10000;
const PATHS = ['/api/status', '/api/health'];

function percentile(sorted, p) {
  if (sorted.length === 0) return 0;
  const idx = Math.min(sorted.length - 1, Math.ceil((p / 100) * sorted.length) - 1);
  return Math.round(sorted[Math.max(0, idx)]);
}

async function main() {
  const baseUrl = (process.argv[2] || process.env.BASE_URL || DEFAULT_BASE_URL).replace(/\/+$/, '');
  const endTime = Date.now() + DURATION_SEC * 1000;
  const startedAt = Date.now();

  const stats = {
    total: 0,
    ok2xx: 0,
    rate429: 0,
    other4xx: 0,
    err5xx: 0,
    netErr: 0,
    first429At: {},
    latencies: [],
    byPath: {},
    abortedReason: null,
  };

  for (const p of PATHS) {
    stats.byPath[p] = { total: 0, ok2xx: 0, rate429: 0, err: 0 };
  }

  let stop = false;
  let seq = 0;

  console.log(`Target: ${baseUrl} | Paths: ${PATHS.join(', ')}`);
  console.log(`Concurrency: ${CONCURRENCY} | Duration: ${DURATION_SEC}s | Auto-stop > ${(MAX_ERROR_RATE * 100).toFixed(0)}% 5xx/net errors\n`);

  async function worker(workerId) {
    let localSeq = workerId;
    while (!stop && Date.now() < endTime) {
      const path = PATHS[localSeq % PATHS.length];
      localSeq += CONCURRENCY;
      const reqNum = ++seq;
      const t0 = Date.now();

      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), REQ_TIMEOUT_MS);
      let status = 0;
      try {
        const res = await fetch(`${baseUrl}${path}`, {
          method: 'GET',
          headers: { Accept: 'application/json' },
          signal: controller.signal,
        });
        status = res.status;
        await res.arrayBuffer().catch(() => {});
      } catch {
        status = -1;
      } finally {
        clearTimeout(timer);
      }

      const ms = Date.now() - t0;
      stats.total += 1;
      stats.latencies.push(ms);
      stats.byPath[path].total += 1;

      if (status >= 200 && status < 300) {
        stats.ok2xx += 1;
        stats.byPath[path].ok2xx += 1;
      } else if (status === 429) {
        stats.rate429 += 1;
        stats.byPath[path].rate429 += 1;
        if (stats.first429At[path] === undefined) {
          stats.first429At[path] = stats.byPath[path].total;
        }
      } else if (status >= 400 && status < 500) {
        stats.other4xx += 1;
      } else if (status >= 500) {
        stats.err5xx += 1;
        stats.byPath[path].err += 1;
      } else {
        stats.netErr += 1;
        stats.byPath[path].err += 1;
      }

      const unexpectedErrors = stats.err5xx + stats.netErr;
      if (stats.total >= 20 && unexpectedErrors / stats.total > MAX_ERROR_RATE) {
        stats.abortedReason = `Unexpected error rate ${((unexpectedErrors / stats.total) * 100).toFixed(1)}% exceeded ${(MAX_ERROR_RATE * 100).toFixed(0)}% at req #${reqNum}`;
        stop = true;
        break;
      }
    }
  }

  await Promise.all(Array.from({ length: CONCURRENCY }, (_, i) => worker(i)));

  const elapsedSec = ((Date.now() - startedAt) / 1000).toFixed(1);
  const sortedLat = stats.latencies.sort((a, b) => a - b);
  const errRate = stats.total ? ((stats.err5xx + stats.netErr) / stats.total) * 100 : 0;

  console.log('=== Load Test Summary ===');
  console.log(`Elapsed:       ${elapsedSec}s`);
  console.log(`Total reqs:    ${stats.total} (${(stats.total / Math.max(0.1, Number(elapsedSec))).toFixed(1)} req/s)`);
  console.log(`2xx OK:        ${stats.ok2xx}`);
  console.log(`429 Limited:   ${stats.rate429}`);
  console.log(`Other 4xx:     ${stats.other4xx}`);
  console.log(`5xx / Net err: ${stats.err5xx} / ${stats.netErr} (${errRate.toFixed(2)}%)`);
  console.log(`Latency (ms):  p50=${percentile(sortedLat, 50)} | p95=${percentile(sortedLat, 95)} | p99=${percentile(sortedLat, 99)} | max=${sortedLat[sortedLat.length - 1] || 0}`);
  console.log('');
  console.log('Per endpoint:');
  for (const p of PATHS) {
    const bp = stats.byPath[p];
    const first429 = stats.first429At[p] !== undefined ? `#${stats.first429At[p]}` : 'none';
    console.log(`  ${p.padEnd(14)} total=${bp.total} | 2xx=${bp.ok2xx} | 429=${bp.rate429} (first ${first429}) | err=${bp.err}`);
  }

  if (stats.abortedReason) {
    console.error(`\nABORTED: ${stats.abortedReason}`);
    process.exit(1);
  }
  console.log('\nLoad test completed within safe error budget.');
}

main().catch((err) => {
  console.error('Load test crashed:', err.message);
  process.exit(1);
});
