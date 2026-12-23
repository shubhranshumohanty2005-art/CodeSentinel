import test from 'node:test';
import assert from 'node:assert/strict';
import {
  AI_CONSENT_VERSION,
  readAiConsent,
  writeAiConsent,
  clearAllAiConsent,
  validatePositiveNumberInput,
} from './aiConsent.js';

function createMemoryStorage() {
  const map = new Map();
  return {
    get length() {
      return map.size;
    },
    key(i) {
      return Array.from(map.keys())[i] ?? null;
    },
    getItem(k) {
      return map.has(k) ? map.get(k) : null;
    },
    setItem(k, v) {
      map.set(k, String(v));
    },
    removeItem(k) {
      map.delete(k);
    },
  };
}

test('per-user consent persists version and timestamp and isolates users', () => {
  const storage = createMemoryStorage();
  assert.equal(readAiConsent('user-a', storage), null);

  const saved = writeAiConsent('user-a', true, storage);
  assert.equal(saved.consented, true);
  assert.equal(saved.version, AI_CONSENT_VERSION);
  assert.ok(Date.parse(saved.timestamp) > 0);

  assert.equal(readAiConsent('user-a', storage)?.consented, true);
  assert.equal(readAiConsent('user-b', storage), null);

  writeAiConsent('user-a', false, storage);
  assert.equal(readAiConsent('user-a', storage), null);
});

test('readAiConsent rejects consent saved under an older AI_CONSENT_VERSION', () => {
  const storage = createMemoryStorage();
  storage.setItem(
    'cs_ai_consent:legacy-user',
    JSON.stringify({
      consented: true,
      version: '2026-12-04',
      timestamp: '2026-12-04T00:00:00.000Z',
    }),
  );
  assert.equal(readAiConsent('legacy-user', storage), null);

  const fresh = writeAiConsent('legacy-user', true, storage);
  assert.equal(fresh.version, AI_CONSENT_VERSION);
  assert.equal(readAiConsent('legacy-user', storage)?.consented, true);
});

test('clearAllAiConsent removes all uid keys and legacy consent key', () => {
  const storage = createMemoryStorage();
  storage.setItem('cs_ai_diff_consent', 'true');
  writeAiConsent('user-1', true, storage);
  writeAiConsent('user-2', true, storage);

  clearAllAiConsent(storage);

  assert.equal(readAiConsent('user-1', storage), null);
  assert.equal(readAiConsent('user-2', storage), null);
  assert.equal(storage.getItem('cs_ai_diff_consent'), null);
});

test('validatePositiveNumberInput catches empty, non-numeric, and < 1 values', () => {
  assert.ok(validatePositiveNumberInput('', 'PR number'));
  assert.ok(validatePositiveNumberInput('abc', 'PR number'));
  assert.ok(validatePositiveNumberInput('0', 'PR number'));
  assert.ok(validatePositiveNumberInput('-3', 'PR number'));
  assert.equal(validatePositiveNumberInput('42', 'PR number'), null);
});
