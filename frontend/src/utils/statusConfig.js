// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

export const DEFAULT_PUBLIC_STATUS_PAGE_URL = 'https://stats.uptimerobot.com/hn7iVIOolF';

/**
 * Resolve the public UptimeRobot status page URL from Vite env with a safe default.
 */
export function getPublicStatusPageUrl(env = typeof import.meta !== 'undefined' ? import.meta.env : undefined) {
  const raw = env && typeof env.VITE_STATUS_PAGE_URL === 'string' ? env.VITE_STATUS_PAGE_URL.trim() : '';
  if (raw && /^https?:\/\//i.test(raw)) {
    return raw;
  }
  return DEFAULT_PUBLIC_STATUS_PAGE_URL;
}
