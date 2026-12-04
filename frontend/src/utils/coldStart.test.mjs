import test from 'node:test';
import assert from 'node:assert/strict';
import {
  COLD_START_MESSAGE,
  isColdStartRetryableError,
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
