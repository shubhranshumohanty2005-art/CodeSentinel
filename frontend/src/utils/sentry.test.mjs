// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import test from 'node:test';
import assert from 'node:assert/strict';
import {
  buildSentryEvent,
  isSentryEnabled,
  parseSentryDsn,
  reportClientError,
  scrubSentryText,
} from './sentry.js';

const VALID_DSN = 'https://abcdef123456@o42.ingest.sentry.io/98765';

test('isSentryEnabled and parseSentryDsn stay disabled when DSN missing, malformed, or HTTP', () => {
  assert.equal(isSentryEnabled({}), false);
  assert.equal(isSentryEnabled({ VITE_SENTRY_DSN: '' }), false);
  assert.equal(isSentryEnabled({ VITE_SENTRY_DSN: '   ' }), false);
  assert.equal(isSentryEnabled({ VITE_SENTRY_DSN: 'http://key@o42.ingest.sentry.io/123' }), false);
  assert.equal(isSentryEnabled({ VITE_SENTRY_DSN: 'not-a-url' }), false);
  assert.equal(isSentryEnabled({ VITE_SENTRY_DSN: 'https://o42.ingest.sentry.io/123' }), false);

  assert.equal(isSentryEnabled({ VITE_SENTRY_DSN: VALID_DSN }), true);
  const parsed = parseSentryDsn(VALID_DSN);
  assert.equal(parsed.endpoint, 'https://o42.ingest.sentry.io/api/98765/envelope/');
  assert.equal(parsed.projectId, '98765');
  assert.equal(parsed.publicKey, 'abcdef123456');
});

test('scrubSentryText redacts tokens, emails, Bearer headers, JWTs, and GitHub URLs', () => {
  const secrets = [
    'ghp_1234567890abcdef',
    'gho_abcdef1234567890',
    'ghs_serverToken12345',
    'github_pat_11ABCDEF_secret123',
    'sk-proj-openaiSecret123456',
    'gsk_groqSecretValue12345',
    'nvapi-nvidiaSecret123456',
    'AIzaSyDummyGoogleApiKey12345',
    'rnd_renderApiToken123456',
    'Bearer supersecrettoken123',
    'alice@private.example.com',
    'https://github.com/acme/private-repo/issues/7',
    'git@github.com:acme/private-repo.git',
  ];
  const scrubbed = scrubSentryText(`Error leaking ${secrets.join(' ')}`);
  for (const secret of secrets) {
    assert.equal(scrubbed.includes(secret), false, `Expected secret to be redacted: ${secret}`);
  }
});

test('buildSentryEvent attaches release, request_id, component, safe URL without query string', () => {
  const err = new TypeError('Failed for alice@example.com on https://github.com/acme/secret');
  err.stack = 'TypeError: ghp_stacksecret12345\n    at render (app.js:10:2)';
  const event = buildSentryEvent(
    err,
    { requestId: 'req-ui-42', component: 'DashboardPage' },
    {
      env: { VITE_GIT_SHA: 'abc123def', VITE_SENTRY_ENVIRONMENT: 'production' },
      location: { origin: 'https://code-sentinel-seven.vercel.app', pathname: '/dashboard' },
    },
  );

  assert.equal(event.release, 'abc123def');
  assert.equal(event.environment, 'production');
  assert.deepEqual(event.tags, { request_id: 'req-ui-42', component: 'DashboardPage' });
  assert.equal(event.request.url, 'https://code-sentinel-seven.vercel.app/dashboard');
  assert.equal(event.request.cookies, undefined);
  assert.equal(event.request.data, undefined);
  assert.equal(JSON.stringify(event).includes('alice@example.com'), false);
  assert.equal(JSON.stringify(event).includes('github.com/acme/secret'), false);
  assert.equal(JSON.stringify(event).includes('ghp_stacksecret12345'), false);
});

test('reportClientError is a no-op without DSN and sends keepalive envelope when configured', () => {
  let called = 0;
  const okWithoutDsn = reportClientError(
    new Error('boom'),
    { requestId: 'req-1' },
    { env: {}, fetchImpl: () => { called += 1; return Promise.resolve(); } },
  );
  assert.equal(okWithoutDsn, false);
  assert.equal(called, 0);

  let captured = null;
  const okWithDsn = reportClientError(
    new Error('Failed with nvapi-secret123456'),
    { requestId: 'req-2', component: 'ScanView' },
    {
      env: { VITE_SENTRY_DSN: VALID_DSN, VITE_GIT_SHA: 'deadbeef' },
      location: { origin: 'https://code-sentinel-seven.vercel.app', pathname: '/scan' },
      fetchImpl: (url, init) => {
        captured = { url, init };
        return Promise.reject(new Error('network down'));
      },
    },
  );
  assert.equal(okWithDsn, true);
  assert.equal(captured.url, 'https://o42.ingest.sentry.io/api/98765/envelope/');
  assert.equal(captured.init.method, 'POST');
  assert.equal(captured.init.keepalive, true);
  assert.equal(captured.init.credentials, 'omit');
  assert.equal(captured.init.body.includes('nvapi-secret123456'), false);
  assert.equal(captured.init.body.includes('deadbeef'), true);
  assert.equal(captured.init.body.includes('req-2'), true);
});
