// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import test from 'node:test';
import assert from 'node:assert/strict';
import {
  COLD_START_MESSAGE,
  formatWakeProgress,
  getColdStartRetryDelay,
  getWakeState,
  isColdStartRetryableError,
  setWakeMessage,
  subscribeWakeState,
  withColdStartRetry,
} from './coldStart.js';

test('isColdStartRetryableError retries 502/503/504/network timeouts but never 4xx', () => {
  assert.equal(isColdStartRetryableError({ response: { status: 503 } }), true);
  assert.equal(isColdStartRetryableError({ response: { status: 502 } }), true);
  assert.equal(isColdStartRetryableError({ code: 'ECONNABORTED' }), true);
  assert.equal(isColdStartRetryableError({ code: 'ERR_NETWORK' }), true);
  assert.equal(isColdStartRetryableError({ response: { status: 401 } }), false);
  assert.equal(isColdStartRetryableError({ response: { status: 403 } }), false);
  assert.equal(isColdStartRetryableError({ response: { status: 429 } }), false);
});

test('withColdStartRetry notifies waking state and succeeds on second attempt', async () => {
  const notices = [];
  let calls = 0;

  const res = await withColdStartRetry(
    async () => {
      calls += 1;
      if (calls === 1) {
        const err = new Error('Gateway Timeout');
        err.response = { status: 504 };
        throw err;
      }
      return { data: { ok: true } };
    },
    {
      onWaking: (msg) => notices.push(msg),
      retryDelayMs: 0,
      slowThresholdMs: 0,
    },
  );

  assert.equal(calls, 2);
  assert.deepEqual(res, { data: { ok: true } });
  assert.deepEqual(notices, [COLD_START_MESSAGE, null]);
});

test('withColdStartRetry does not retry non-cold-start 401 errors', async () => {
  let calls = 0;
  const notices = [];

  await assert.rejects(
    () =>
      withColdStartRetry(
        async () => {
          calls += 1;
          const err = new Error('Unauthorized');
          err.response = { status: 401 };
          throw err;
        },
        {
          onWaking: (msg) => notices.push(msg),
          retryDelayMs: 0,
          slowThresholdMs: 0,
        },
      ),
    { message: 'Unauthorized' },
  );

  assert.equal(calls, 1);
  assert.deepEqual(notices, []);
});

test('getColdStartRetryDelay applies capped exponential backoff', () => {
  assert.equal(getColdStartRetryDelay(1, 1500, 10000), 1500);
  assert.equal(getColdStartRetryDelay(2, 1500, 10000), 3000);
  assert.equal(getColdStartRetryDelay(3, 1500, 10000), 6000);
  assert.equal(getColdStartRetryDelay(4, 1500, 10000), 10000);
  assert.equal(getColdStartRetryDelay(1, 0, 10000), 0);
  assert.equal(getColdStartRetryDelay(1, -50, 10000), 0);
});

test('withColdStartRetry backs off across multiple attempts and passes retry metadata', async () => {
  const delays = [];
  const events = [];
  let calls = 0;

  const res = await withColdStartRetry(
    async () => {
      calls += 1;
      if (calls < 3) {
        const err = new Error('Service Unavailable');
        err.response = { status: 503 };
        throw err;
      }
      return { data: { ready: true } };
    },
    {
      onWaking: (msg, meta) => events.push({ msg, meta }),
      retryDelayMs: 500,
      maxRetryDelayMs: 5000,
      maxAttempts: 3,
      slowThresholdMs: 0,
      sleepFn: async (ms) => {
        delays.push(ms);
      },
    },
  );

  assert.equal(calls, 3);
  assert.deepEqual(res, { data: { ready: true } });
  assert.deepEqual(delays, [500, 1000]);
  assert.deepEqual(events, [
    { msg: COLD_START_MESSAGE, meta: { attempt: 2, maxAttempts: 3 } },
    { msg: COLD_START_MESSAGE, meta: { attempt: 3, maxAttempts: 3 } },
    { msg: null, meta: undefined },
  ]);
});

test('withColdStartRetry rejects after exhausting maxAttempts and clears waking state', async () => {
  const notices = [];
  let calls = 0;

  await assert.rejects(
    () =>
      withColdStartRetry(
        async () => {
          calls += 1;
          const err = new Error('Bad Gateway');
          err.response = { status: 502 };
          throw err;
        },
        {
          onWaking: (msg) => notices.push(msg),
          retryDelayMs: 100,
          maxAttempts: 2,
          slowThresholdMs: 0,
          sleepFn: async () => {},
        },
      ),
    { message: 'Bad Gateway' },
  );

  assert.equal(calls, 2);
  assert.deepEqual(notices, [COLD_START_MESSAGE, null]);
});

test('COLD_START_MESSAGE clearly mentions waking the server and ~50s cold-start window', () => {
  assert.match(COLD_START_MESSAGE, /waking the server/i);
  assert.match(COLD_START_MESSAGE, /50s/i);
  assert.match(COLD_START_MESSAGE, /free-tier/i);
});

test('formatWakeProgress includes attempt and elapsed time hints safely', () => {
  assert.equal(formatWakeProgress(), COLD_START_MESSAGE);
  assert.equal(formatWakeProgress({ attempt: 1, maxAttempts: 1 }), COLD_START_MESSAGE);
  assert.equal(formatWakeProgress({ elapsedSeconds: 0 }), COLD_START_MESSAGE);
  assert.equal(formatWakeProgress({ elapsedSeconds: 12.9 }), `${COLD_START_MESSAGE} (12s elapsed)`);
  assert.equal(
    formatWakeProgress({ attempt: 2, maxAttempts: 2 }),
    `${COLD_START_MESSAGE} (Attempt 2 of 2)`,
  );
  assert.equal(
    formatWakeProgress({ attempt: 2, maxAttempts: 3, elapsedSeconds: 8 }),
    `${COLD_START_MESSAGE} (Attempt 2 of 3 · 8s elapsed)`,
  );
  assert.equal(
    formatWakeProgress({ attempt: 9, maxAttempts: 2, elapsedSeconds: -5 }),
    `${COLD_START_MESSAGE} (Attempt 2 of 2)`,
  );
});

test('setWakeMessage and subscribeWakeState share metadata and preserve startedAt across retries', () => {
  setWakeMessage(null);
  const snapshots = [];
  const unsubscribe = subscribeWakeState((message, meta) => {
    snapshots.push({ message, meta: meta ? { ...meta } : null });
  });

  try {
    setWakeMessage(COLD_START_MESSAGE, { attempt: 1, maxAttempts: 2, startedAt: 1000 });
    setWakeMessage(COLD_START_MESSAGE, { attempt: 2, maxAttempts: 2 });
    assert.deepEqual(getWakeState(), {
      message: COLD_START_MESSAGE,
      meta: { attempt: 2, maxAttempts: 2, startedAt: 1000 },
    });

    setWakeMessage(null);
    assert.deepEqual(getWakeState(), { message: null, meta: null });
  } finally {
    unsubscribe();
    setWakeMessage(null);
  }

  assert.equal(snapshots.length, 4);
  assert.deepEqual(snapshots[0], { message: null, meta: null });
  assert.deepEqual(snapshots[1], {
    message: COLD_START_MESSAGE,
    meta: { attempt: 1, maxAttempts: 2, startedAt: 1000 },
  });
  assert.deepEqual(snapshots[2], {
    message: COLD_START_MESSAGE,
    meta: { attempt: 2, maxAttempts: 2, startedAt: 1000 },
  });
  assert.deepEqual(snapshots[3], { message: null, meta: null });
});
