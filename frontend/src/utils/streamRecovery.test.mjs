import test from 'node:test';
import assert from 'node:assert/strict';
import {
  executeStreamPost,
  parseSseFrames,
  readSseStreamWithRecovery,
} from './sseStream.js';

function makeChunkedResponse(chunks) {
  const encoder = new TextEncoder();
  let idx = 0;
  return {
    body: {
      getReader() {
        return {
          async read() {
            if (idx >= chunks.length) {
              return { done: true, value: undefined };
            }
            const next = chunks[idx++];
            if (next instanceof Error) {
              throw next;
            }
            return { done: false, value: encoder.encode(next) };
          },
        };
      },
    },
  };
}

test('parseSseFrames handles CRLF frames, keep-alive comments, split JSON, and flush at EOF', () => {
  const first = parseSseFrames(
    ': keep-alive\r\n\r\nevent: progress\r\ndata: {"job_id":"j1","percent":25}\r\n\r\nevent: result\r\ndata: {"report":{"score":9'
  );
  assert.equal(first.events.length, 1);
  assert.equal(first.events[0].eventType, 'progress');
  assert.equal(first.events[0].payload.job_id, 'j1');

  const second = parseSseFrames(`${first.rest}5}}`, { flush: true });
  assert.equal(second.events.length, 1);
  assert.equal(second.events[0].eventType, 'result');
  assert.equal(second.events[0].payload.report.score, 95);
  assert.equal(second.rest, '');
});

test('readSseStreamWithRecovery parses split chunks and trailing EOF frame without final blank line', async () => {
  const progressSeen = [];
  const res = await readSseStreamWithRecovery({
    response: makeChunkedResponse([
      'event: progress\ndata: {"job_id":"dep_1","status":"analyzing","percent":55,"message":"Checking 12 of 34 packages..."}\n\n',
      ': keep-alive\n\n',
      'event: result\ndata: {"job_id":"dep_1","report":{"healthScore":82,"packages":[]}}',
    ]),
    apiBase: 'http://localhost:8000/api',
    repoId: 'octo_app',
    getToken: async () => 'tok-1',
    onProgress: (p) => progressSeen.push(p),
  });

  assert.equal(progressSeen.length, 1);
  assert.equal(progressSeen[0].message, 'Checking 12 of 34 packages...');
  assert.equal(res.data.report.healthScore, 82);
  assert.equal(res.data.job_id, 'dep_1');
});

test('readSseStreamWithRecovery throws server error event immediately without polling', async () => {
  let polled = false;
  await assert.rejects(
    () =>
      readSseStreamWithRecovery({
        response: makeChunkedResponse([
          'event: progress\ndata: {"job_id":"dep_err","percent":10}\n\n',
          'event: error\ndata: {"error":"Daily scan limit reached","code":"DEP_HEALTH_DAILY_LIMIT_EXCEEDED","status_code":429,"retry_after":60}\n\n',
        ]),
        apiBase: 'http://localhost:8000/api',
        repoId: 'octo_app',
        getToken: async () => 'tok-1',
        fetchFn: async () => {
          polled = true;
          throw new Error('Should not poll when server sends terminal error');
        },
      }),
    (err) => {
      assert.equal(err.status, 429);
      assert.equal(err.code, 'DEP_HEALTH_DAILY_LIMIT_EXCEEDED');
      assert.equal(err.retryAfter, 60);
      return true;
    }
  );
  assert.equal(polled, false);
});

test('readSseStreamWithRecovery falls back to polling with backoff when stream drops without terminal event', async () => {
  const progressSeen = [];
  const sleepDelays = [];
  const tokenCalls = [];
  let pollCount = 0;

  const res = await readSseStreamWithRecovery({
    response: makeChunkedResponse([
      'event: progress\ndata: {"job_id":"dep_drop","status":"analyzing","percent":55,"message":"Checking 10 of 40 packages..."}\n\n',
      ': keep-alive\n\n',
      new Error('network chunk terminated early'),
    ]),
    apiBase: 'http://localhost:8000/api',
    repoId: 'octo_app',
    getToken: async (forceRefresh) => {
      tokenCalls.push(forceRefresh);
      return forceRefresh ? 'tok-fresh' : 'tok-stale';
    },
    onProgress: (p) => progressSeen.push(p),
    pollDelaysMs: [2000, 4000],
    maxPollMs: 60000,
    sleepFn: async (ms) => {
      sleepDelays.push(ms);
    },
    fetchFn: async (url) => {
      assert.match(url, /\/api\/jobs\/octo_app\/dep_drop\/$/);
      pollCount += 1;
      if (pollCount === 1) {
        return {
          ok: true,
          status: 200,
          async json() {
            return { job: { status: 'analyzing', percent: 75, message: 'Calling AI...' } };
          },
        };
      }
      return {
        ok: true,
        status: 200,
        async json() {
          return {
            job: {
              status: 'done',
              percent: 100,
              report: { healthScore: 91, packages: [], recovered: true },
            },
          };
        },
      };
    },
  });

  assert.equal(pollCount, 2);
  assert.deepEqual(sleepDelays, [2000, 4000]);
  assert.equal(res.recovered, true);
  assert.equal(res.data.report.healthScore, 91);
  assert.ok(progressSeen.some((p) => p.status === 'recovering'));
  assert.deepEqual(tokenCalls, [false]);
});

test('readSseStreamWithRecovery surfaces clear timeout error when polling expires without completion', async () => {
  let nowOffset = 0;
  const origNow = Date.now;
  Date.now = () => 1000000 + nowOffset;
  try {
    await assert.rejects(
      () =>
        readSseStreamWithRecovery({
          response: makeChunkedResponse([
            'event: progress\ndata: {"job_id":"dep_timeout","percent":20}\n\n',
          ]),
          apiBase: 'http://localhost:8000/api',
          repoId: 'octo_app',
          getToken: async () => 'tok-1',
          pollDelaysMs: [2000, 4000],
          maxPollMs: 5000,
          sleepFn: async (ms) => {
            nowOffset += ms;
          },
          fetchFn: async () => ({
            ok: true,
            status: 200,
            async json() {
              return { job: { status: 'analyzing', percent: 60 } };
            },
          }),
        }),
      (err) => {
        assert.equal(err.code, 'STREAM_TIMEOUT');
        assert.match(err.message, /timed out/i);
        return true;
      }
    );
  } finally {
    Date.now = origNow;
  }
});

test('executeStreamPost refreshes Firebase token on retry and does not persist errors', async () => {
  const tokenCalls = [];
  const authHeaders = [];
  let attempt = 0;

  await assert.rejects(
    () =>
      executeStreamPost({
        apiBase: 'http://localhost:8000/api',
        path: '/dep-health/',
        body: { repo: 'octo/app', include_ai: false },
        opts: { refreshToken: true },
        getIdToken: async (forceRefresh) => {
          tokenCalls.push(Boolean(forceRefresh));
          return forceRefresh ? 'tok-refreshed' : 'tok-old';
        },
        isFirebaseAuth401: () => false,
        fetchFn: async (_url, init) => {
          attempt += 1;
          authHeaders.push(init.headers.Authorization);
          return {
            ok: false,
            status: 500,
            headers: new Headers(),
            async json() {
              return { error: 'Temporary server error', code: 'INTERNAL_ERROR' };
            },
          };
        },
      }),
    (err) => err.status === 500 && /Temporary server error/.test(err.message)
  );

  assert.equal(attempt, 1);
  assert.deepEqual(tokenCalls, [true]);
  assert.deepEqual(authHeaders, ['Bearer tok-refreshed']);

  // Next retry with refreshToken succeeds over SSE
  const okRes = await executeStreamPost({
    apiBase: 'http://localhost:8000/api',
    path: '/dep-health/',
    body: { repo: 'octo/app', include_ai: false },
    opts: { refreshToken: true },
    getIdToken: async (forceRefresh) => {
      tokenCalls.push(Boolean(forceRefresh));
      return 'tok-retry-2';
    },
    isFirebaseAuth401: () => false,
    fetchFn: async (_url, init) => {
      authHeaders.push(init.headers.Authorization);
      const sse = makeChunkedResponse([
        'event: progress\ndata: {"job_id":"dep_ok","percent":50,"message":"Checking..."}\n\n',
        'event: result\ndata: {"job_id":"dep_ok","report":{"healthScore":100,"packages":[]}}\n\n',
      ]);
      return {
        ok: true,
        status: 200,
        headers: new Headers({ 'content-type': 'text/event-stream' }),
        body: sse.body,
      };
    },
  });

  assert.equal(okRes.data.report.healthScore, 100);
  assert.deepEqual(tokenCalls, [true, true]);
  assert.deepEqual(authHeaders, ['Bearer tok-refreshed', 'Bearer tok-retry-2']);
});

test('executeStreamPost retries 503 honoring Retry-After up to 3 attempts', async () => {
  const sleepDelays = [];
  const progress = [];
  let attempts = 0;

  const errResponse = () => ({
    ok: false,
    status: 503,
    headers: new Headers({ 'retry-after': '5' }),
    clone() {
      return this;
    },
    async json() {
      return { error: 'Rate limit service temporarily unavailable', retryAfter: 5 };
    },
  });

  await assert.rejects(
    () =>
      executeStreamPost({
        apiBase: 'http://localhost:8000/api',
        path: '/agents/repo-health/run/',
        body: { repo: 'octo/app' },
        opts: {
          onProgress: (p) => progress.push(p),
          sleepFn: async (ms) => {
            sleepDelays.push(ms);
          },
        },
        getIdToken: async () => 'tok-1',
        isFirebaseAuth401: () => false,
        fetchFn: async () => {
          attempts += 1;
          return errResponse();
        },
      }),
    (err) => err.status === 503 && err.retryAfter === 5
  );

  // 1 initial attempt + 3 retries = 4 attempts, 3 sleeps of 5s each.
  assert.equal(attempts, 4);
  assert.deepEqual(sleepDelays, [5000, 5000, 5000]);
  assert.ok(progress.some((p) => /retrying automatically/i.test(p.message)));
});

test('executeStreamPost recovers when 503 clears on retry', async () => {
  let attempts = 0;
  const res = await executeStreamPost({
    apiBase: 'http://localhost:8000/api',
    path: '/agents/repo-health/run/',
    body: { repo: 'octo/app' },
    opts: { sleepFn: async () => {} },
    getIdToken: async () => 'tok-1',
    isFirebaseAuth401: () => false,
    fetchFn: async () => {
      attempts += 1;
      if (attempts === 1) {
        return {
          ok: false,
          status: 503,
          headers: new Headers({ 'retry-after': '1' }),
          clone() {
            return this;
          },
          async json() {
            return { retryAfter: 1 };
          },
        };
      }
      const sse = makeChunkedResponse([
        'event: result\ndata: {"job_id":"health_1","report":{"healthSummary":"ok"}}\n\n',
      ]);
      return {
        ok: true,
        status: 200,
        headers: new Headers({ 'content-type': 'text/event-stream' }),
        body: sse.body,
      };
    },
  });

  assert.equal(attempts, 2);
  assert.equal(res.data.report.healthSummary, 'ok');
});

test('executeStreamPost preserves initialPercent and shows countdown on 503 retry', async () => {
  const progress = [];
  let attempts = 0;

  await executeStreamPost({
    apiBase: 'http://localhost:8000/api',
    path: '/agents/repo-health/batch/run/',
    body: { repo: 'octo/app' },
    opts: {
      initialPercent: 64,
      onProgress: (p) => progress.push(p),
      sleepFn: async () => {},
    },
    getIdToken: async () => 'tok-1',
    isFirebaseAuth401: () => false,
    fetchFn: async () => {
      attempts += 1;
      if (attempts === 1) {
        return {
          ok: false,
          status: 503,
          headers: new Headers({ 'retry-after': '7' }),
          clone() {
            return this;
          },
          async json() {
            return { retryAfter: 7 };
          },
        };
      }
      const sse = makeChunkedResponse([
        'event: result\ndata: {"runId":"batch_1","status":"running","percent":72}\n\n',
      ]);
      return {
        ok: true,
        status: 200,
        headers: new Headers({ 'content-type': 'text/event-stream' }),
        body: sse.body,
      };
    },
  });

  assert.equal(progress.length, 1);
  assert.equal(progress[0].percent, 64);
  assert.equal(progress[0].retryAfterSec, 7);
  assert.match(progress[0].message, /retrying automatically in 7s \(attempt 1 of 3\)/i);
});
