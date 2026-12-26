// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { describe, it, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import worker, { resetEdgeRateLimiter } from '../src/index.js';

const BASE_ENV = {
  ORIGINS: ['https://codesentinel-1-w52d.onrender.com'],
  ALLOWED_ORIGINS: 'https://code-sentinel-seven.vercel.app',
  EDGE_RATE_LIMIT_PER_MIN: '120',
  MAX_BODY_BYTES: String(2 * 1024 * 1024),
  HEALTH_CACHE_TTL_SEC: '30',
  ORIGIN_TIMEOUT_MS: '500',
  EDGE_ORIGIN_SECRET: 'test-edge-secret-value',
};

const VALID_UA = 'Mozilla/5.0 (compatible; CodeSentinelTest/1.0)';
const VERCEL_ORIGIN = 'https://code-sentinel-seven.vercel.app';
const EXPOSED_LIST = [
  'X-RateLimit-Limit',
  'X-RateLimit-Remaining',
  'X-RateLimit-Reset',
  'Retry-After',
  'X-Request-ID',
  'X-Integrity-Token',
];

function makeReq(path, { method = 'GET', headers = {}, body = undefined, cf = undefined } = {}) {
  const reqHeaders = new Headers({
    'User-Agent': VALID_UA,
    'CF-Connecting-IP': '198.51.100.10',
    ...headers,
  });
  const req = new Request(`https://codesentinel-edge.example.workers.dev${path}`, {
    method,
    headers: reqHeaders,
    body,
  });
  if (cf) {
    Object.defineProperty(req, 'cf', { value: cf });
  }
  return req;
}

describe('CodeSentinel Cloudflare Worker', () => {
  const originalFetch = globalThis.fetch;
  const originalCachesDescriptor = Object.getOwnPropertyDescriptor(globalThis, 'caches');

  beforeEach(() => {
    resetEdgeRateLimiter();
    delete globalThis.caches;
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    if (originalCachesDescriptor) {
      Object.defineProperty(globalThis, 'caches', originalCachesDescriptor);
    } else {
      delete globalThis.caches;
    }
  });

  it('returns 404 JSON for non-/api/ paths', async () => {
    let called = false;
    globalThis.fetch = async () => {
      called = true;
      return new Response('nope');
    };
    const res = await worker.fetch(makeReq('/robots.txt'), BASE_ENV);
    assert.equal(res.status, 404);
    assert.equal(called, false);
    assert.match(res.headers.get('Content-Type') || '', /application\/json/);
    const json = await res.json();
    assert.equal(json.error, true);
    assert.ok(res.headers.get('X-Request-ID'));
  });

  it('answers CORS preflight OPTIONS with 204 and exposes required headers', async () => {
    const res = await worker.fetch(
      makeReq('/api/repos/', {
        method: 'OPTIONS',
        headers: { Origin: VERCEL_ORIGIN },
      }),
      BASE_ENV
    );
    assert.equal(res.status, 204);
    assert.equal(res.headers.get('Access-Control-Allow-Origin'), VERCEL_ORIGIN);
    assert.equal(res.headers.get('Access-Control-Allow-Credentials'), 'true');
    assert.ok(res.headers.get('X-Request-ID'));

    // Verify disallowed origin is rejected on preflight
    const badRes = await worker.fetch(
      makeReq('/api/repos/', {
        method: 'OPTIONS',
        headers: { Origin: 'https://evil.example.com' },
      }),
      BASE_ENV
    );
    assert.equal(badRes.status, 403);
    assert.equal(badRes.headers.get('Access-Control-Allow-Origin'), null);

    // Verify exposed headers on actual API response
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    const apiRes = await worker.fetch(
      makeReq('/api/status/', { headers: { Origin: VERCEL_ORIGIN } }),
      BASE_ENV
    );
    const exposed = apiRes.headers.get('Access-Control-Expose-Headers') || '';
    for (const h of EXPOSED_LIST) {
      assert.ok(exposed.includes(h), `Expected ${h} in Access-Control-Expose-Headers: ${exposed}`);
    }
  });

  it('streams SSE responses without buffering and sets streaming headers', async () => {
    const encoder = new TextEncoder();
    let emitSecondChunk;
    const stream = new ReadableStream({
      start(controller) {
        controller.enqueue(encoder.encode('data: {"step":1}\n\n'));
        emitSecondChunk = () => {
          controller.enqueue(encoder.encode('data: {"step":2}\n\n'));
          controller.close();
        };
      },
    });

    globalThis.fetch = async () =>
      new Response(stream, {
        status: 200,
        headers: { 'Content-Type': 'text/event-stream; charset=utf-8' },
      });

    const res = await worker.fetch(
      makeReq('/api/pr-review/analyze/', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Origin: VERCEL_ORIGIN },
        body: JSON.stringify({ repo: 'a/b', pr_number: 1 }),
      }),
      BASE_ENV
    );

    assert.equal(res.status, 200);
    assert.equal(res.headers.get('X-Accel-Buffering'), 'no');
    assert.equal(res.headers.get('Cache-Control'), 'no-cache');
    assert.equal(res.headers.get('Access-Control-Allow-Origin'), VERCEL_ORIGIN);

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    const first = await reader.read();
    assert.equal(first.done, false);
    assert.match(decoder.decode(first.value), /"step":1/);

    // Second chunk has not even been emitted yet — proving zero buffering!
    emitSecondChunk();
    const second = await reader.read();
    assert.equal(second.done, false);
    assert.match(decoder.decode(second.value), /"step":2/);
    const end = await reader.read();
    assert.equal(end.done, true);
  });

  it('caches GET /api/health for 30s and bypasses cache for ?deep=true', async () => {
    const store = new Map();
    Object.defineProperty(globalThis, 'caches', {
      configurable: true,
      value: {
        default: {
          async match(req) {
            const saved = store.get(req.url);
            return saved ? saved.clone() : undefined;
          },
          async put(req, res) {
            store.set(req.url, res.clone());
          },
        },
      },
    });

    let calls = 0;
    globalThis.fetch = async (url) => {
      calls += 1;
      return new Response(JSON.stringify({ status: 'ok', call: calls, url }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    const r1 = await worker.fetch(makeReq('/api/health'), BASE_ENV);
    assert.equal(r1.status, 200);
    assert.equal(r1.headers.get('X-Cache-Status'), 'MISS');
    assert.equal(r1.headers.get('Cache-Control'), 'public, max-age=30');
    assert.equal(calls, 1);

    const r2 = await worker.fetch(makeReq('/api/health/'), BASE_ENV);
    assert.equal(r2.status, 200);
    assert.equal(r2.headers.get('X-Cache-Status'), 'HIT');
    assert.equal(calls, 1);
    const body2 = await r2.json();
    assert.equal(body2.call, 1);

    const rDeep = await worker.fetch(makeReq('/api/health?deep=true'), BASE_ENV);
    assert.equal(rDeep.status, 200);
    assert.equal(calls, 2);
  });

  it('retries once on GET 502 and timeout, but never retries POST 502', async () => {
    let getCalls = 0;
    globalThis.fetch = async () => {
      getCalls += 1;
      if (getCalls === 1) {
        return new Response(JSON.stringify({ error: true }), {
          status: 502,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    const getRes = await worker.fetch(makeReq('/api/repos/'), BASE_ENV);
    assert.equal(getRes.status, 200);
    assert.equal(getCalls, 2);

    // Timeout retry once then succeed
    let timeoutCalls = 0;
    globalThis.fetch = async () => {
      timeoutCalls += 1;
      if (timeoutCalls === 1) {
        throw new Error('AbortError: timeout');
      }
      return new Response(JSON.stringify({ recovered: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };
    const retryRes = await worker.fetch(makeReq('/api/status/'), BASE_ENV);
    assert.equal(retryRes.status, 200);
    assert.equal(timeoutCalls, 2);

    // POST 502 must NOT retry
    let postCalls = 0;
    globalThis.fetch = async () => {
      postCalls += 1;
      return new Response(JSON.stringify({ error: true }), {
        status: 502,
        headers: { 'Content-Type': 'application/json' },
      });
    };
    const postRes = await worker.fetch(
      makeReq('/api/auth/session/', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ firebase_token: 'abc' }),
      }),
      BASE_ENV
    );
    assert.equal(postRes.status, 502);
    assert.equal(postCalls, 1);
  });

  it('returns clean 503 JSON with Retry-After: 15 on origin timeout or HTML 502', async () => {
    globalThis.fetch = async (_url, init) =>
      new Promise((_resolve, reject) => {
        init.signal.addEventListener('abort', () => reject(new Error('Origin timeout')));
      });

    const timeoutRes = await worker.fetch(
      makeReq('/api/status/'),
      { ...BASE_ENV, ORIGIN_TIMEOUT_MS: '30' }
    );
    assert.equal(timeoutRes.status, 503);
    assert.equal(timeoutRes.headers.get('Retry-After'), '15');
    assert.match(timeoutRes.headers.get('Content-Type') || '', /application\/json/);
    const timeoutJson = await timeoutRes.json();
    assert.equal(timeoutJson.error, true);
    assert.equal(timeoutJson.retry_after, 15);

    globalThis.fetch = async () =>
      new Response('<html><body>Bad Gateway</body></html>', {
        status: 502,
        headers: { 'Content-Type': 'text/html' },
      });
    const htmlRes = await worker.fetch(makeReq('/api/repos/'), BASE_ENV);
    assert.equal(htmlRes.status, 503);
    assert.equal(htmlRes.headers.get('Retry-After'), '15');
    assert.match(htmlRes.headers.get('Content-Type') || '', /application\/json/);
  });

  it('blocks known scanner and empty User-Agents with 403 JSON', async () => {
    globalThis.fetch = async () => {
      throw new Error('origin must not be called');
    };

    const scanners = ['sqlmap/1.7', 'Nikto/2.1.6', 'Nmap Scripting Engine', 'masscan/1.3', 'zgrab/0.x', 'DirBuster', 'Acunetix'];
    for (const ua of scanners) {
      const res = await worker.fetch(makeReq('/api/status/', { headers: { 'User-Agent': ua } }), BASE_ENV);
      assert.equal(res.status, 403, `Expected 403 for UA: ${ua}`);
      assert.equal((await res.json()).code, 'FORBIDDEN_CLIENT');
    }

    const emptyUaReq = new Request('https://codesentinel-edge.example.workers.dev/api/status/', {
      method: 'GET',
      headers: { 'CF-Connecting-IP': '198.51.100.10' },
    });
    const emptyRes = await worker.fetch(emptyUaReq, BASE_ENV);
    assert.equal(emptyRes.status, 403);
    assert.equal((await emptyRes.json()).code, 'FORBIDDEN_CLIENT');
  });

  it('blocks injection and traversal patterns with 400 JSON', async () => {
    globalThis.fetch = async () => {
      throw new Error('origin must not be called');
    };

    const paths = [
      '/api/files?path=%2e%2e/secret',
      '/api/search?q=../etc/passwd',
      '/api/search?q=test%00.txt',
      '/api/search?q=1+union+select+password+from+users',
      '/api/search?q=<script>alert(1)</script>',
    ];
    for (const p of paths) {
      const res = await worker.fetch(makeReq(p), BASE_ENV);
      assert.equal(res.status, 400, `Expected 400 for path: ${p}`);
      assert.equal((await res.json()).code, 'BAD_REQUEST');
    }

    // Raw un-normalized path traversals (e.g. curl --path-as-is before URL normalization)
    for (const rawPath of ['/api/../etc/passwd', '/api/files/%2e%2e/secret']) {
      const rawTraversalReq = {
        url: `https://codesentinel-edge.example.workers.dev${rawPath}`,
        method: 'GET',
        headers: new Headers({
          'User-Agent': VALID_UA,
          'CF-Connecting-IP': '198.51.100.10',
        }),
      };
      const rawRes = await worker.fetch(rawTraversalReq, BASE_ENV);
      assert.equal(rawRes.status, 400, `Expected 400 for raw path: ${rawPath}`);
      assert.equal((await rawRes.json()).code, 'BAD_REQUEST');
    }
  });

  it('blocks oversized bodies (> 2 MB Content-Length) with 413 JSON', async () => {
    globalThis.fetch = async () => {
      throw new Error('origin must not be called');
    };
    const res = await worker.fetch(
      makeReq('/api/docs/commit/', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Content-Length': String(2 * 1024 * 1024 + 1),
        },
        body: '{}',
      }),
      BASE_ENV
    );
    assert.equal(res.status, 413);
    assert.equal((await res.json()).code, 'PAYLOAD_TOO_LARGE');
  });

  it('enforces loose per-IP edge rate limit with 429 JSON and Retry-After', async () => {
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });

    const tightEnv = { ...BASE_ENV, EDGE_RATE_LIMIT_PER_MIN: '3' };
    for (let i = 0; i < 3; i += 1) {
      const res = await worker.fetch(makeReq('/api/status/'), tightEnv);
      assert.equal(res.status, 200);
    }

    const blocked = await worker.fetch(makeReq('/api/status/'), tightEnv);
    assert.equal(blocked.status, 429);
    assert.ok(Number(blocked.headers.get('Retry-After')) >= 1);
    assert.equal(blocked.headers.get('X-RateLimit-Remaining'), '0');
    const json = await blocked.json();
    assert.equal(json.code, 'RATE_LIMITED');
  });

  it('injects X-Edge-Secret, strips spoofed client secret, forwards CF-Connecting-IP and X-Request-ID', async () => {
    let seenHeaders = null;
    let seenUrl = '';
    globalThis.fetch = async (url, init) => {
      seenUrl = url;
      seenHeaders = new Headers(init.headers);
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    };

    const res = await worker.fetch(
      makeReq('/api/auth/me/', {
        headers: {
          'X-Edge-Secret': 'spoofed-by-client',
          'X-Request-ID': 'req-12345678-abcd',
          'CF-Connecting-IP': '203.0.113.42',
        },
      }),
      BASE_ENV
    );

    assert.equal(res.status, 200);
    assert.equal(seenUrl, 'https://codesentinel-1-w52d.onrender.com/api/auth/me/');
    assert.equal(seenHeaders.get('X-Edge-Secret'), 'test-edge-secret-value');
    assert.equal(seenHeaders.get('CF-Connecting-IP'), '203.0.113.42');
    assert.equal(seenHeaders.get('X-Request-ID'), 'req-12345678-abcd');
    assert.equal(res.headers.get('X-Request-ID'), 'req-12345678-abcd');
  });

  it('leaves geo/ASN blocking off by default and supports optional toggle', async () => {
    globalThis.fetch = async () =>
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });

    const allowedByDefault = await worker.fetch(
      makeReq('/api/status/', { cf: { country: 'XX', asn: 64512 } }),
      BASE_ENV
    );
    assert.equal(allowedByDefault.status, 200);

    const geoBlocked = await worker.fetch(
      makeReq('/api/status/', { cf: { country: 'XX', asn: 64512 } }),
      { ...BASE_ENV, BLOCKED_COUNTRIES: 'XX' }
    );
    assert.equal(geoBlocked.status, 403);
    assert.equal((await geoBlocked.json()).code, 'FORBIDDEN_REGION');
  });
});
