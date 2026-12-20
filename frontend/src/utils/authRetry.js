// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

/**
 * Pure helpers for Firebase 401 token refresh-and-retry and React Query persistence filtering.
 */

export function isFirebaseAuth401(status, code) {
  return status === 401 && code !== 'GITHUB_TOKEN_EXPIRED' && code !== 'GITHUB_TOKEN_MISSING';
}

export function shouldDehydrateSuccessQuery(query) {
  return query?.state?.status === 'success';
}

/**
 * Attempt a single forced Firebase ID token refresh on a Firebase 401 response.
 * Returns the retried request promise, or null if not retryable / retry already attempted.
 */
export async function retryWithFreshToken(error, { getIdToken, replayRequest, onAuthFailed }) {
  const status = error?.response?.status;
  const data = error?.response?.data || {};
  const config = error?.config;

  if (!isFirebaseAuth401(status, data.code)) {
    return null;
  }

  if (!config || config._authRetried) {
    onAuthFailed?.();
    return null;
  }

  config._authRetried = true;
  const freshToken = await Promise.resolve(getIdToken(true)).catch(() => null);
  if (!freshToken) {
    onAuthFailed?.();
    return null;
  }

  config.headers = config.headers || {};
  config.headers.Authorization = `Bearer ${freshToken}`;
  return replayRequest(config);
}
