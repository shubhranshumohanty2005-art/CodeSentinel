#!/usr/bin/env node
// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

'use strict';

/**
 * CodeSentinel authenticated smoke test (Node 20+, zero dependencies).
 *
 * Usage:
 *   TEST_AUTH_TOKEN="<firebase-id-token>" node scripts/smoke-test.js [baseUrl]
 *
 * Optional env vars:
 *   BASE_URL           Target API base URL (default: https://codesentinel-1-w52d.onrender.com)
 *   TEST_AUTH_TOKEN    Firebase ID token for authenticated checks (NEVER printed)
 *   SMOKE_TEST_REPO    Optional "owner/repo" for SSE completion + 3-stream concurrency test
 *   SMOKE_TEST_PR      Optional PR number for report GET endpoints (default: 1)
 */

const DEFAULT_BASE_URL = 'https://codesentinel-1-w52d.onrender.com';
const TIMEOUT_MS = 30000;
const SSE_TIMEOUT_MS = 90000;

function parseArgs(argv) {
  let baseUrl = process.env.BASE_URL || DEFAULT_BASE_URL;
  for (const arg of argv.slice(2)) {
    if (arg === '--help' || arg === '-h') {
      console.log(
        [
          'Usage: TEST_AUTH_TOKEN="<token>" node scripts/smoke-test.js [baseUrl]',
          '',
          'Env vars:',
          '  BASE_URL         API origin (default: https://codesentinel-1-w52d.onrender.com)',
          '  TEST_AUTH_TOKEN  Firebase ID token (required; never printed)',
          '  SMOKE_TEST_REPO  Optional owner/repo to run SSE completion + 3-stream cap test',
          '  SMOKE_TEST_PR    Optional PR number for report reads (default: 1)',
        ].join('\n')
      );
      process.exit(0);
    } else if (!arg.startsWith('-')) {
      baseUrl = arg;
    }
  }
  return baseUrl.replace(/\/+$/, '');
}

async function req(url, opts = {}, timeoutMs = TIMEOUT_MS) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(url, { ...opts, signal: controller.signal });
    return res;
  } finally {
    clearTimeout(timer);
  }
}

async function readSseOutcome(res) {
  if (!res.body) {
    return { terminalEvent: null, hasData: false };
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let terminalEvent = null;
  let hasData = false;

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    const chunk = decoder.decode(value, { stream: true });
    if (chunk.trim()) hasData = true;
    buffer += chunk;
    const frames = buffer.split(/\r?\n\r?\n/);
    buffer = frames.pop() || '';
    for (const frame of frames) {
      const match = frame.match(/^event:\s*(\S+)/m);
      if (match && (match[1] === 'result' || match[1] === 'error')) {
        terminalEvent = match[1];
      }
    }
  }
  if (!terminalEvent && buffer.trim()) {
    const match = buffer.match(/^event:\s*(\S+)/m);
    if (match && (match[1] === 'result' || match[1] === 'error')) {
      terminalEvent = match[1];
    }
  }
  return { terminalEvent, hasData };
}

function pad(str, len) {
  const s = String(str);
  return s.length >= len ? s.slice(0, len) : s + ' '.repeat(len - s.length);
}

async function main() {
  const baseUrl = parseArgs(process.argv);
  const token = (process.env.TEST_AUTH_TOKEN || '').trim();
  const repo = (process.env.SMOKE_TEST_REPO || '').trim();
  const prNumber = Number(process.env.SMOKE_TEST_PR || 1) || 1;
  const repoId = repo ? repo.replace('/', '_') : 'octo_smoke-check';

  if (!token) {
    console.error('ERROR: TEST_AUTH_TOKEN environment variable is required.');
    console.error('See docs/SMOKE_TEST.md for how to obtain a Firebase ID token.');
    process.exit(1);
  }

  const authHeaders = {
    Authorization: `Bearer ${token}`,
    Accept: 'application/json',
  };

  // Fetch short-lived client integrity token for EXPENSIVE endpoints
  try {
    const intRes = await req(`${baseUrl}/api/auth/integrity-token/`, { headers: authHeaders });
    if (intRes.ok) {
      const intJson = await intRes.json().catch(() => ({}));
      const intTok = intJson.integrityToken || intRes.headers.get('x-integrity-token');
      if (intTok) authHeaders['X-Integrity-Token'] = intTok;
    }
  } catch {
    // Proceed without integrity token; probe results will reflect server enforcement
  }

  console.log(`Target: ${baseUrl}`);
  console.log(`Auth token: provided (redacted) | SSE repo: ${repo || 'not set (SSE test skipped)'}`);
  console.log('');

  const results = [];

  function record(name, methodPath, status, expected, ok, note = '') {
    results.push({ name, methodPath, status, expected, ok, note });
  }

  // 1. Profile check (/api/auth/me/)
  try {
    const res = await req(`${baseUrl}/api/auth/me/`, { headers: authHeaders });
    const ok = res.status === 200 || res.status === 404;
    record('Auth Me', 'GET /api/auth/me/', res.status, '200/404', ok);
  } catch (err) {
    record('Auth Me', 'GET /api/auth/me/', 'ERR', '200/404', false, err.message);
  }

  // 2. Cheap read / non-AI validation probes across all 5 core tools (zero AI cost, zero false 429/5xx)
  const toolProbes = [
    {
      name: 'PR Review (read)',
      method: 'GET',
      path: `/api/pr-review/report/${encodeURIComponent(repoId)}/${prNumber}/`,
      expected: '200/404',
      valid: [200, 404],
    },
    {
      name: 'Security Scan (read)',
      method: 'GET',
      path: `/api/security-scan/report/${encodeURIComponent(repoId)}/${prNumber}/`,
      expected: '200/404',
      valid: [200, 404],
    },
    {
      name: 'Docs Gen (probe)',
      method: 'POST',
      path: '/api/docs/generate/',
      body: '{}',
      expected: '400',
      valid: [400],
    },
    {
      name: 'Bug Triage (probe)',
      method: 'POST',
      path: '/api/bug-triage/analyze/',
      body: '{}',
      expected: '400',
      valid: [400],
    },
    {
      name: 'Test Scaffold (probe)',
      method: 'POST',
      path: '/api/test-scaffolding/generate/',
      body: '{}',
      expected: '400',
      valid: [400],
    },
  ];

  for (const probe of toolProbes) {
    try {
      const headers = probe.body
        ? { ...authHeaders, 'Content-Type': 'application/json' }
        : authHeaders;
      const res = await req(`${baseUrl}${probe.path}`, {
        method: probe.method,
        headers,
        body: probe.body,
      });
      const ok = probe.valid.includes(res.status) && res.status !== 429 && res.status < 500;
      const note = res.status === 429 ? 'Unexpected 429' : res.status >= 500 ? 'Server error' : '';
      record(probe.name, `${probe.method} ${probe.path}`, res.status, probe.expected, ok, note);
    } catch (err) {
      record(probe.name, `${probe.method} ${probe.path}`, 'ERR', probe.expected, false, err.message);
    }
  }

  // 3. SSE completion + slot release + 3-concurrent-stream cap check
  if (repo) {
    const sseUrl = `${baseUrl}/api/dep-health/?stream=true`;
    const sseBody = JSON.stringify({ repo, include_ai: false });
    const sseHeaders = {
      ...authHeaders,
      'Content-Type': 'application/json',
      Accept: 'text/event-stream, application/json',
    };

    try {
      const singleRes = await req(sseUrl, { method: 'POST', headers: sseHeaders, body: sseBody }, SSE_TIMEOUT_MS);
      if (singleRes.status === 200) {
        const outcome = await readSseOutcome(singleRes);
        const ok = outcome.terminalEvent === 'result' || outcome.terminalEvent === 'error';
        record('SSE Single', 'POST /api/dep-health/?stream=true', singleRes.status, '200+term', ok, outcome.terminalEvent || 'no-terminal');
      } else {
        record('SSE Single', 'POST /api/dep-health/?stream=true', singleRes.status, '200+term', false);
      }
    } catch (err) {
      record('SSE Single', 'POST /api/dep-health/?stream=true', 'ERR', '200+term', false, err.message);
    }

    // Fire 3 concurrent streams; expect at least one 429 CONCURRENT_STREAM_LIMIT
    try {
      const responses = await Promise.all([
        req(sseUrl, { method: 'POST', headers: sseHeaders, body: sseBody }, SSE_TIMEOUT_MS),
        req(sseUrl, { method: 'POST', headers: sseHeaders, body: sseBody }, SSE_TIMEOUT_MS),
        req(sseUrl, { method: 'POST', headers: sseHeaders, body: sseBody }, SSE_TIMEOUT_MS),
      ]);
      const statuses = responses.map((r) => r.status);
      let sawCap429 = false;
      for (const r of responses) {
        if (r.status === 429) {
          const text = await r.text().catch(() => '');
          if (text.includes('CONCURRENT_STREAM_LIMIT')) sawCap429 = true;
        } else {
          await readSseOutcome(r).catch(() => {});
        }
      }
      record(
        'SSE 3x Cap',
        '3x POST /api/dep-health/?stream=true',
        statuses.join(','),
        'contains 429',
        sawCap429,
        sawCap429 ? 'slot cap enforced' : 'no CONCURRENT_STREAM_LIMIT (fast stream or redis lag)'
      );
    } catch (err) {
      record('SSE 3x Cap', '3x POST /api/dep-health/?stream=true', 'ERR', 'contains 429', false, err.message);
    }
  } else {
    record('SSE Single', 'POST /api/dep-health/?stream=true', 'SKIP', '200+term', true, 'set SMOKE_TEST_REPO');
    record('SSE 3x Cap', '3x POST /api/dep-health/?stream=true', 'SKIP', 'contains 429', true, 'set SMOKE_TEST_REPO');
  }

  // Print pass/fail table
  console.log(
    `${pad('Check', 22)} | ${pad('Endpoint', 44)} | ${pad('Status', 11)} | ${pad('Expected', 12)} | ${pad('Result', 6)} | Note`
  );
  console.log('-'.repeat(115));
  let failed = 0;
  for (const r of results) {
    if (!r.ok) failed += 1;
    const statusLabel = r.status === 'SKIP' ? 'SKIP' : r.ok ? 'PASS' : 'FAIL';
    console.log(
      `${pad(r.name, 22)} | ${pad(r.methodPath, 44)} | ${pad(r.status, 11)} | ${pad(r.expected, 12)} | ${pad(statusLabel, 6)} | ${r.note}`
    );
  }
  console.log('');
  if (failed > 0) {
    console.error(`${failed} smoke check(s) failed.`);
    process.exit(1);
  }
  console.log('All executed smoke checks passed.');
}

main().catch((err) => {
  console.error('Smoke test crashed:', err.message);
  process.exit(1);
});
