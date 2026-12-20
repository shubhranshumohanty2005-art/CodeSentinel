// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

/**
 * Zero-dependency optional Sentry envelope reporter for CodeSentinel frontend.
 *
 * - Completely disabled (no-op, zero network requests) when VITE_SENTRY_DSN is unset/empty.
 * - Uses Sentry's HTTPS envelope ingest API via fetch(..., { keepalive: true, credentials: 'omit' })
 *   so the initial JS bundle stays lean with zero new npm dependencies.
 * - Scrubs tokens, emails, and GitHub repo URLs before sending; never sends request bodies or cookies.
 */

const DEFAULT_RELEASE = '1.4.2';
const MAX_TEXT_LEN = 1000;
const MAX_STACK_LEN = 2000;

const URL_CREDS_RE = /((?:rediss?|https?|postgres(?:ql)?):\/\/[^:\s/@]+:)([^@\s/]+)(@)/gi;
const AUTH_SCHEME_RE = /\b(Bearer|Basic|Token)\s+[A-Za-z0-9._~+/=-]{4,}/gi;
const TOKEN_RE =
  /\b(?:github_pat_[A-Za-z0-9_]{6,}|gh[pousr]_[A-Za-z0-9._-]{6,}|sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{8,}|gsk_[A-Za-z0-9_-]{8,}|nvapi-[A-Za-z0-9_-]{8,}|AIza[0-9A-Za-z_-]{12,}|rnd_[A-Za-z0-9_-]{8,})/g;
const JWT_RE = /\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b/g;
const GITHUB_URL_RE = /(?:https?:\/\/(?:www\.)?github\.com\/[^\s'"<>)\]}]+|git@github\.com:[^\s'"<>)\]}]+)/gi;
const EMAIL_RE = /\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b/g;
const SAFE_TAG_VALUE_RE = /[^A-Za-z0-9._:/-]+/g;

function getRuntimeEnv(envOverride) {
  if (envOverride && typeof envOverride === 'object') {
    return envOverride;
  }
  try {
    if (typeof import.meta !== 'undefined' && import.meta.env) {
      return import.meta.env;
    }
  } catch {
    // Non-Vite runtime
  }
  return {};
}

function generateEventId() {
  try {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      return crypto.randomUUID().replace(/-/g, '');
    }
  } catch {
    // Fallback below
  }
  const now = Date.now().toString(16).padStart(12, '0');
  const rand = Math.floor(Math.random() * 0xffffffffffff)
    .toString(16)
    .padStart(12, '0');
  return `${now}${rand}00000000`.slice(0, 32);
}

/**
 * Redact tokens, auth headers, JWTs, GitHub repo URLs, and email addresses from text.
 */
export function scrubSentryText(text, maxLength = MAX_TEXT_LEN) {
  if (text === null || text === undefined) return '';
  return String(text)
    .replace(URL_CREDS_RE, '$1[REDACTED]$3')
    .replace(AUTH_SCHEME_RE, '$1 [REDACTED]')
    .replace(TOKEN_RE, '[TOKEN_REDACTED]')
    .replace(JWT_RE, '[JWT_REDACTED]')
    .replace(GITHUB_URL_RE, '[GITHUB_URL_REDACTED]')
    .replace(EMAIL_RE, '[EMAIL_REDACTED]')
    .slice(0, maxLength);
}

/**
 * Parse a Sentry HTTPS DSN (`https://<publicKey>@<host>/<projectId>`).
 * Returns null if missing, malformed, or not HTTPS.
 */
export function parseSentryDsn(rawDsn) {
  if (typeof rawDsn !== 'string') return null;
  const trimmed = rawDsn.trim();
  if (!trimmed) return null;

  try {
    const url = new URL(trimmed);
    if (url.protocol !== 'https:') return null;
    const publicKey = url.username;
    const projectId = url.pathname.replace(/^\/+|\/+$/g, '');
    if (!publicKey || !projectId || !/^\d+$/.test(projectId)) return null;
    return {
      dsn: trimmed,
      publicKey,
      host: url.host,
      projectId,
      endpoint: `https://${url.host}/api/${projectId}/envelope/`,
    };
  } catch {
    return null;
  }
}

/**
 * Return true only when VITE_SENTRY_DSN is set to a valid Sentry HTTPS DSN.
 */
export function isSentryEnabled(envOverride) {
  const env = getRuntimeEnv(envOverride);
  return parseSentryDsn(env.VITE_SENTRY_DSN) !== null;
}

function sanitizeTagValue(value) {
  if (!value) return undefined;
  const cleaned = String(value).trim().replace(SAFE_TAG_VALUE_RE, '').slice(0, 64);
  return cleaned || undefined;
}

function resolvePageUrl(locationOverride) {
  const loc = locationOverride ?? (typeof window !== 'undefined' ? window.location : null);
  if (!loc || !loc.origin || !loc.pathname) return undefined;
  return scrubSentryText(`${loc.origin}${loc.pathname}`, 300);
}

/**
 * Build a minimal, PII-scrubbed Sentry event payload and envelope string.
 */
export function buildSentryEvent(error, { requestId, component } = {}, options = {}) {
  const env = getRuntimeEnv(options.env);
  const eventId = generateEventId();
  const timestamp = new Date().toISOString();

  const errObj = error instanceof Error ? error : null;
  const rawName = errObj?.name || 'Error';
  const rawMessage = errObj ? errObj.message : String(error ?? 'Unknown client error');
  const rawStack = typeof errObj?.stack === 'string' ? errObj.stack : '';

  const tags = {};
  const cleanRequestId = sanitizeTagValue(requestId);
  if (cleanRequestId) tags.request_id = cleanRequestId;
  const cleanComponent = sanitizeTagValue(component);
  if (cleanComponent) tags.component = cleanComponent;

  const payload = {
    event_id: eventId,
    timestamp,
    platform: 'javascript',
    level: 'error',
    release: env.VITE_GIT_SHA || DEFAULT_RELEASE,
    environment: env.VITE_SENTRY_ENVIRONMENT || env.MODE || 'production',
    exception: {
      values: [
        {
          type: scrubSentryText(rawName, 120) || 'Error',
          value: scrubSentryText(rawMessage, MAX_TEXT_LEN) || 'Unknown client error',
        },
      ],
    },
  };

  if (Object.keys(tags).length > 0) {
    payload.tags = tags;
  }

  if (rawStack) {
    payload.extra = {
      stack: scrubSentryText(rawStack, MAX_STACK_LEN),
    };
  }

  const pageUrl = resolvePageUrl(options.location);
  if (pageUrl) {
    payload.request = { url: pageUrl };
  }

  return payload;
}

/**
 * Asynchronously report a sanitized client error to Sentry's envelope endpoint.
 * Safe no-op when VITE_SENTRY_DSN is unset. Swallows all transport errors.
 */
export function reportClientError(error, { requestId, component } = {}, options = {}) {
  try {
    const env = getRuntimeEnv(options.env);
    const parsed = parseSentryDsn(env.VITE_SENTRY_DSN);
    if (!parsed) return false;

    const fetchFn = options.fetchImpl ?? (typeof fetch === 'function' ? fetch : null);
    if (!fetchFn) return false;

    const payload = buildSentryEvent(error, { requestId, component }, { env, location: options.location });
    const header = JSON.stringify({
      event_id: payload.event_id,
      sent_at: payload.timestamp,
      dsn: parsed.dsn,
    });
    const itemHeader = JSON.stringify({ type: 'event' });
    const envelope = `${header}\n${itemHeader}\n${JSON.stringify(payload)}`;

    const maybePromise = fetchFn(parsed.endpoint, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/x-sentry-envelope',
      },
      body: envelope,
      keepalive: true,
      credentials: 'omit',
    });

    if (maybePromise && typeof maybePromise.catch === 'function') {
      maybePromise.catch(() => {
        // Telemetry failures must never affect the user interface
      });
    }
    return true;
  } catch {
    return false;
  }
}
