// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

/**
 * Pure per-user AI data-sharing consent persistence and form validation helpers.
 */

export const AI_CONSENT_VERSION = '2026-12-24';
export const CONSENT_KEY_PREFIX = 'cs_ai_consent:';
const LEGACY_CONSENT_KEY = 'cs_ai_diff_consent';

function defaultStorage() {
  return typeof window !== 'undefined' ? window.localStorage : null;
}

export function getConsentStorageKey(uid) {
  return `${CONSENT_KEY_PREFIX}${uid || 'anonymous'}`;
}

export function readAiConsent(uid, storage = defaultStorage()) {
  if (!storage) return null;
  try {
    const raw = storage.getItem(getConsentStorageKey(uid));
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (
      parsed
      && parsed.consented === true
      && parsed.version === AI_CONSENT_VERSION
      && parsed.timestamp
    ) {
      return parsed;
    }
    return null;
  } catch {
    return null;
  }
}

export function writeAiConsent(uid, consented, storage = defaultStorage()) {
  if (!storage) return null;
  const key = getConsentStorageKey(uid);
  try {
    storage.removeItem(LEGACY_CONSENT_KEY);
    if (!consented) {
      storage.removeItem(key);
      return null;
    }
    const record = {
      consented: true,
      version: AI_CONSENT_VERSION,
      timestamp: new Date().toISOString(),
    };
    storage.setItem(key, JSON.stringify(record));
    return record;
  } catch {
    return null;
  }
}

export function clearAllAiConsent(storage = defaultStorage()) {
  if (!storage) return;
  try {
    storage.removeItem(LEGACY_CONSENT_KEY);
    if (typeof storage.length === 'number' && typeof storage.key === 'function') {
      for (let i = storage.length - 1; i >= 0; i--) {
        const k = storage.key(i);
        if (k && k.startsWith(CONSENT_KEY_PREFIX)) {
          storage.removeItem(k);
        }
      }
    }
  } catch {
    // ignore storage errors
  }
}

export function validatePositiveNumberInput(rawValue, label = 'number') {
  const trimmed = String(rawValue ?? '').trim();
  if (!trimmed) {
    return `Please enter a ${label} (1 or greater).`;
  }
  if (!/^\d+$/.test(trimmed)) {
    return `${label} must be a positive whole number.`;
  }
  const num = Number(trimmed);
  if (!Number.isSafeInteger(num) || num < 1) {
    return `${label} must be 1 or greater.`;
  }
  return null;
}
