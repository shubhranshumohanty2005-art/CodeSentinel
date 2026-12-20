// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

/**
 * Lightweight PII-scrubbed frontend error reporter.
 * Sends sanitized error payloads to Sentry's ingest envelope endpoint
 * only when VITE_SENTRY_DSN is configured (keeps initial JS bundle lean).
 */

const TOKEN_RE = /(Bearer\s+|gh[pousr]_)[A-Za-z0-9._-]+/gi;

function scrub(str) {
  return String(str || '').replace(TOKEN_RE, '$1[REDACTED]').slice(0, 1000);
}

function parseDsn(dsn) {
  try {
    const url = new URL(dsn);
    const publicKey = url.username;
    const projectId = url.pathname.replace(/^\/+/, '');
    if (!publicKey || !projectId) return null;
    return {
      endpoint: `${url.protocol}//${url.host}/api/${projectId}/envelope/`,
      dsn,
      publicKey,
    };
  } catch {
    return null;
  }
}

export function initFrontendErrorTracking() {
  const rawDsn = import.meta.env.VITE_SENTRY_DSN;
  if (!rawDsn || typeof window === 'undefined') return;
  const parsed = parseDsn(rawDsn.trim());
  if (!parsed) return;

  const sendError = (type, value) => {
    const payload = {
      event_id: crypto.randomUUID ? crypto.randomUUID().replace(/-/g, '') : `${Date.now()}`,
      timestamp: new Date().toISOString(),
      platform: 'javascript',
      environment: import.meta.env.MODE,
      exception: {
        values: [{ type: scrub(type), value: scrub(value) }],
      },
      request: {
        url: window.location.origin + window.location.pathname,
      },
    };
    const envelope = `${JSON.stringify({ dsn: parsed.dsn })}\n${JSON.stringify({ type: 'event' })}\n${JSON.stringify(payload)}`;
    try {
      navigator.sendBeacon?.(parsed.endpoint, envelope);
    } catch {
      // Never throw from telemetry
    }
  };

  window.addEventListener('error', (event) => {
    sendError(event.error?.name || 'Error', event.message || 'Unhandled window error');
  });

  window.addEventListener('unhandledrejection', (event) => {
    const reason = event.reason;
    sendError(reason?.name || 'UnhandledRejection', reason?.message || String(reason));
  });
}
