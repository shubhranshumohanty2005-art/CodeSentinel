// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

/**
 * Render Free cold-start wake-up helper.
 * Render Free sleeps after 15 minutes of idle traffic; the first request can take ~30–60s.
 * - prefetchBackendHealth(): non-blocking warm-up ping on Landing and Login mount.
 * - withColdStartRetry(): surfaces a friendly wake-up status after slowThresholdMs or on
 *   transient 502/503/504/network/timeout errors, retrying once automatically.
 */

export const COLD_START_MESSAGE =
  'Waking up the server, this can take up to a minute...';

const DEFAULT_PROD_API = 'https://codesentinel-1-w52d.onrender.com/api';

let lastPrefetchAt = 0;
let activeWakeMessage = null;
const wakeListeners = new Set();

function emitWakeState() {
  for (const listener of wakeListeners) {
    try {
      listener(activeWakeMessage);
    } catch {
      // Never let UI listener failure break API retries
    }
  }
}

export function setWakeMessage(message) {
  const next = message || null;
  if (activeWakeMessage === next) return;
  activeWakeMessage = next;
  emitWakeState();
}

export function subscribeWakeState(listener) {
  wakeListeners.add(listener);
  listener(activeWakeMessage);
  return () => wakeListeners.delete(listener);
}

export function resolveApiBaseUrl() {
  if (typeof window === 'undefined') return DEFAULT_PROD_API;
  const env = import.meta?.env || {};
  const isLocal =
    window.location.hostname === 'localhost' ||
    window.location.hostname === '127.0.0.1';
  if (isLocal) {
    return env.VITE_API_BASE_URL || env.VITE_API_URL || 'http://localhost:8000/api';
  }
  return env.VITE_API_BASE_URL || env.VITE_API_URL || DEFAULT_PROD_API;
}

export function prefetchBackendHealth(baseUrl = resolveApiBaseUrl(), minIntervalMs = 60000) {
  if (typeof fetch !== 'function') return;
  const now = Date.now();
  if (now - lastPrefetchAt < minIntervalMs) return;
  lastPrefetchAt = now;

  const trimmed = String(baseUrl || '').replace(/\/+$/, '');
  if (!trimmed) return;

  try {
    fetch(`${trimmed}/health`, {
      method: 'GET',
      mode: 'cors',
      cache: 'no-store',
    }).catch(() => {});
  } catch {
    // Non-blocking warm-up ping
  }
}

export function isColdStartRetryableError(error) {
  if (!error) return false;
  const status = error.response?.status;
  if (status && status >= 400 && status < 500) {
    return false;
  }
  if (status === 502 || status === 503 || status === 504) {
    return true;
  }
  return error.code === 'ECONNABORTED' || error.code === 'ERR_NETWORK' || !error.response;
}

const defaultSleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export function getColdStartRetryDelay(attempt = 1, baseDelayMs = 1500, maxDelayMs = 10000) {
  const base = Number(baseDelayMs);
  if (!Number.isFinite(base) || base <= 0) return 0;
  const max = Number.isFinite(Number(maxDelayMs)) && Number(maxDelayMs) > 0 ? Number(maxDelayMs) : base;
  const exponent = Math.max(0, Math.floor(Number(attempt) || 1) - 1);
  return Math.min(max, Math.round(base * 2 ** exponent));
}

export async function withColdStartRetry(fn, options = {}) {
  const {
    onWaking = setWakeMessage,
    retryDelayMs = 1500,
    maxRetryDelayMs = 10000,
    slowThresholdMs = 3500,
    maxAttempts = 2,
    sleepFn = defaultSleep,
  } = options;

  const safeMaxAttempts = Math.max(1, Math.floor(Number(maxAttempts) || 2));
  let slowTimer = null;
  let notified = false;
  const notify = (meta) => {
    notified = true;
    onWaking?.(COLD_START_MESSAGE, meta);
  };

  if (slowThresholdMs > 0) {
    slowTimer = setTimeout(() => notify({ attempt: 1, maxAttempts: safeMaxAttempts }), slowThresholdMs);
  }

  try {
    for (let attempt = 1; attempt <= safeMaxAttempts; attempt += 1) {
      try {
        return await fn();
      } catch (err) {
        if (attempt >= safeMaxAttempts || !isColdStartRetryableError(err)) {
          throw err;
        }
        notify({ attempt: attempt + 1, maxAttempts: safeMaxAttempts });
        const delayMs = getColdStartRetryDelay(attempt, retryDelayMs, maxRetryDelayMs);
        if (delayMs > 0) {
          await sleepFn(delayMs);
        }
      }
    }
  } finally {
    if (slowTimer) clearTimeout(slowTimer);
    if (notified) {
      onWaking?.(null);
    }
  }
}
