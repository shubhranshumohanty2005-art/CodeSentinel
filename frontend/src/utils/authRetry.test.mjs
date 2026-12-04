import test from 'node:test';
import assert from 'node:assert/strict';
import {
  isFirebaseAuth401,
  shouldDehydrateSuccessQuery,
  retryWithFreshToken,
} from './authRetry.js';

test('shouldDehydrateSuccessQuery never persists error or pending queries', () => {
  assert.equal(shouldDehydrateSuccessQuery({ state: { status: 'success' } }), true);
  assert.equal(shouldDehydrateSuccessQuery({ state: { status: 'error' } }), false);
  assert.equal(shouldDehydrateSuccessQuery({ state: { status: 'pending' } }), false);
});

test('retryWithFreshToken refreshes token via getIdToken(true) and retries once on 401', async () => {
  let refreshCalls = 0;
  let replayCalls = 0;
  let authFailedCalls = 0;

  const config = { url: '/repos', headers: { Authorization: 'Bearer expired-tok' } };
  const error = {
    config,
    response: { status: 401, data: { code: 'AUTH_TOKEN_EXPIRED', error: 'expired' } },
  };

  const result = await retryWithFreshToken(error, {
    getIdToken: async (force) => {
      assert.equal(force, true);
      refreshCalls += 1;
      return 'fresh-tok';
    },
    replayRequest: async (cfg) => {
      replayCalls += 1;
      assert.equal(cfg.headers.Authorization, 'Bearer fresh-tok');
      assert.equal(cfg._authRetried, true);
      return { data: { repos: [{ id: 1 }] } };
    },
    onAuthFailed: () => {
      authFailedCalls += 1;
    },
  });

  assert.deepEqual(result, { data: { repos: [{ id: 1 }] } });
  assert.equal(refreshCalls, 1);
  assert.equal(replayCalls, 1);
  assert.equal(authFailedCalls, 0);
});

test('retryWithFreshToken stops after one retry and fires onAuthFailed when 401 persists', async () => {
  let authFailedCalls = 0;
  const second401 = {
    config: { url: '/repos', _authRetried: true, headers: {} },
    response: { status: 401, data: { code: 'AUTH_TOKEN_REVOKED' } },
  };

  const res = await retryWithFreshToken(second401, {
    getIdToken: async () => 'should-not-be-called',
    replayRequest: async () => {
      throw new Error('should not replay twice');
    },
    onAuthFailed: () => {
      authFailedCalls += 1;
    },
  });

  assert.equal(res, null);
  assert.equal(authFailedCalls, 1);
});

test('isFirebaseAuth401 distinguishes Firebase 401 from GitHub OAuth 401', () => {
  assert.equal(isFirebaseAuth401(401, 'AUTH_TOKEN_EXPIRED'), true);
  assert.equal(isFirebaseAuth401(401, undefined), true);
  assert.equal(isFirebaseAuth401(401, 'GITHUB_TOKEN_EXPIRED'), false);
  assert.equal(isFirebaseAuth401(401, 'GITHUB_TOKEN_MISSING'), false);
  assert.equal(isFirebaseAuth401(500, 'INTERNAL'), false);
});
