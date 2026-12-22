// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import test from 'node:test';
import assert from 'node:assert/strict';
import { COLD_START_MESSAGE } from './coldStart.js';
import {
  DEFAULT_ERROR_MESSAGE,
  DEFAULT_RATE_LIMIT_MESSAGE,
  SERVICE_BUSY_MESSAGE,
  formatColdStartStatus,
  formatRateLimitMessage,
  formatRetryAfterDuration,
  formatServiceBusyMessage,
  getSafeErrorMessage,
  sanitizeRequestId,
} from './errorDisplay.js';

test('formatRateLimitMessage formats seconds, minutes, and safe fallbacks', () => {
  assert.equal(formatRateLimitMessage(0), DEFAULT_RATE_LIMIT_MESSAGE);
  assert.equal(formatRateLimitMessage(1), 'Too many requests. Please try again in 1 second.');
  assert.equal(formatRateLimitMessage(5), 'Too many requests. Please try again in 5 seconds.');
  assert.equal(formatRateLimitMessage(4.2), 'Too many requests. Please try again in 5 seconds.');
  assert.equal(formatRateLimitMessage(45), 'Too many requests. Please try again in 45 seconds.');
  assert.equal(formatRateLimitMessage(60), 'Too many requests. Please try again in 1 minute.');
  assert.equal(formatRateLimitMessage(120), 'Too many requests. Please try again in 2 minutes.');
  assert.equal(
    formatRateLimitMessage(125),
    'Too many requests. Please try again in 2 minutes and 5 seconds.',
  );
  assert.equal(formatRateLimitMessage(61), 'Too many requests. Please try again in 1 minute and 1 second.');
  assert.equal(formatRateLimitMessage(undefined), DEFAULT_RATE_LIMIT_MESSAGE);
  assert.equal(formatRateLimitMessage(null), DEFAULT_RATE_LIMIT_MESSAGE);
  assert.equal(formatRateLimitMessage(''), DEFAULT_RATE_LIMIT_MESSAGE);
  assert.equal(formatRateLimitMessage(Number.NaN), DEFAULT_RATE_LIMIT_MESSAGE);
  assert.equal(formatRateLimitMessage(-10), DEFAULT_RATE_LIMIT_MESSAGE);
  assert.equal(formatRateLimitMessage(Number.POSITIVE_INFINITY), DEFAULT_RATE_LIMIT_MESSAGE);
  assert.equal(formatRateLimitMessage('not-a-number'), DEFAULT_RATE_LIMIT_MESSAGE);
});

test('formatRetryAfterDuration returns null for invalid or non-positive values', () => {
  assert.equal(formatRetryAfterDuration(0), null);
  assert.equal(formatRetryAfterDuration(undefined), null);
  assert.equal(formatRetryAfterDuration(Number.NaN), null);
  assert.equal(formatRetryAfterDuration(30), '30 seconds');
});

test('formatServiceBusyMessage returns the friendly 503 message', () => {
  assert.equal(formatServiceBusyMessage(), 'Service is busy, retrying automatically');
  assert.equal(formatServiceBusyMessage(), SERVICE_BUSY_MESSAGE);
});

test('sanitizeRequestId allows alphanumeric/hex/dash up to 64 chars only', () => {
  assert.equal(sanitizeRequestId('abc-123-DEF'), 'abc-123-DEF');
  assert.equal(sanitizeRequestId('  550e8400-e29b-41d4-a716-446655440000  '), '550e8400-e29b-41d4-a716-446655440000');
  assert.equal(sanitizeRequestId('a'.repeat(64)), 'a'.repeat(64));
  assert.equal(sanitizeRequestId('a'.repeat(65)), null);
  assert.equal(sanitizeRequestId('req id with space'), null);
  assert.equal(sanitizeRequestId('<script>alert(1)</script>'), null);
  assert.equal(sanitizeRequestId('req_with_underscore'), null);
  assert.equal(sanitizeRequestId('../etc/passwd'), null);
  assert.equal(sanitizeRequestId(''), null);
  assert.equal(sanitizeRequestId(12345), null);
});

test('getSafeErrorMessage preserves clean message and extracts validated requestId', () => {
  assert.deepEqual(
    getSafeErrorMessage({
      message: 'Repository not found.',
      requestId: 'req-0192abcd-1234',
    }),
    {
      message: 'Repository not found.',
      requestId: 'req-0192abcd-1234',
    },
  );

  assert.deepEqual(
    getSafeErrorMessage({
      response: {
        headers: { 'X-Request-ID': 'deadbeef-1234' },
        data: { error: 'Upstream failed.' },
      },
    }),
    {
      message: 'Upstream failed.',
      requestId: 'deadbeef-1234',
    },
  );

  assert.deepEqual(
    getSafeErrorMessage({
      response: {
        headers: { get: (name) => (name === 'x-request-id' ? 'hdr-999' : undefined) },
        data: { message: 'Header lookup works.' },
      },
    }),
    {
      message: 'Header lookup works.',
      requestId: 'hdr-999',
    },
  );

  assert.deepEqual(
    getSafeErrorMessage({
      message: 'Bad ID ignored.',
      requestId: 'x'.repeat(80),
    }),
    {
      message: 'Bad ID ignored.',
      requestId: null,
    },
  );

  assert.deepEqual(
    getSafeErrorMessage({
      message: 'Unsafe ID ignored.',
      request_id: '<img src=x onerror=alert(1)>',
    }),
    {
      message: 'Unsafe ID ignored.',
      requestId: null,
    },
  );
});

test('getSafeErrorMessage strips stack traces, HTML, and secrets', () => {
  assert.deepEqual(
    getSafeErrorMessage('Database timeout\n    at query (/app/db.js:42:11)\n    at run (/app/index.js:10:5)'),
    {
      message: 'Database timeout',
      requestId: null,
    },
  );

  assert.deepEqual(
    getSafeErrorMessage('Traceback (most recent call last):\n  File "app.py", line 12, in <module>\nKeyError: "x"'),
    {
      message: DEFAULT_ERROR_MESSAGE,
      requestId: null,
    },
  );

  assert.deepEqual(
    getSafeErrorMessage('<!DOCTYPE html><html><body><h1>502 Bad Gateway</h1></body></html>'),
    {
      message: DEFAULT_ERROR_MESSAGE,
      requestId: null,
    },
  );

  assert.deepEqual(
    getSafeErrorMessage('<script>alert(1)</script>Failed'),
    {
      message: DEFAULT_ERROR_MESSAGE,
      requestId: null,
    },
  );

  assert.deepEqual(
    getSafeErrorMessage('Auth failed with Bearer eyJhbGciOiJIUzI1NiIs.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc123def456'),
    {
      message: 'Auth failed with Bearer [REDACTED]',
      requestId: null,
    },
  );

  assert.deepEqual(
    getSafeErrorMessage('Invalid token ghp_1234567890abcdefghij'),
    {
      message: 'Invalid token [REDACTED]',
      requestId: null,
    },
  );

  assert.deepEqual(
    getSafeErrorMessage('<b>Rate limit</b> reached'),
    {
      message: 'Rate limit reached',
      requestId: null,
    },
  );

  assert.deepEqual(getSafeErrorMessage(null), {
    message: DEFAULT_ERROR_MESSAGE,
    requestId: null,
  });

  const longResult = getSafeErrorMessage('x'.repeat(400));
  assert.equal(longResult.message.length, 280);
  assert.equal(longResult.message.endsWith('...'), true);
});

test('formatColdStartStatus formats attempt progress safely', () => {
  assert.equal(formatColdStartStatus(), COLD_START_MESSAGE);
  assert.equal(formatColdStartStatus(1, 1), COLD_START_MESSAGE);
  assert.equal(formatColdStartStatus(1, 3), `${COLD_START_MESSAGE} (Attempt 1 of 3)`);
  assert.equal(formatColdStartStatus(2, 3), `${COLD_START_MESSAGE} (Attempt 2 of 3)`);
  assert.equal(formatColdStartStatus(5, 3), `${COLD_START_MESSAGE} (Attempt 3 of 3)`);
  assert.equal(formatColdStartStatus(Number.NaN, 3), COLD_START_MESSAGE);
});
