// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { COLD_START_MESSAGE } from './coldStart.js';

export const DEFAULT_ERROR_MESSAGE = 'Something went wrong. Please try again.';
export const DEFAULT_RATE_LIMIT_MESSAGE = 'Too many requests. Please try again in a moment.';
export const SERVICE_BUSY_MESSAGE = 'Service is busy, retrying automatically';

const REQUEST_ID_RE = /^[A-Za-z0-9-]{1,64}$/;
const MAX_MESSAGE_LENGTH = 280;

const HTML_DOC_RE = /<(!doctype|html|head|body|script|style|iframe|svg)\b/i;
const HTML_TAG_RE = /<[^>]{0,200}>/g;
const STACK_START_RE = /^(?:Traceback\s*\(most recent call last\):|\s*at\s+\S+\s*\()/im;
const STACK_LINE_RE =
  /^\s*(?:at\s+.+|File\s+"[^"]+",\s+line\s+\d+|Traceback\b|Caused by:|node:internal\/)/i;

const TOKEN_PATTERNS = [
  { re: /(Bearer\s+)[A-Za-z0-9._~+/-]+=*/gi, replacement: '$1[REDACTED]' },
  { re: /\b(?:gh[pousr]|github_pat)_[A-Za-z0-9._-]+/gi, replacement: '[REDACTED]' },
  { re: /\bAIza[0-9A-Za-z_-]{20,}\b/g, replacement: '[REDACTED]' },
  { re: /\b(?:sk|nvapi|gsk)[_-][A-Za-z0-9._-]{12,}/gi, replacement: '[REDACTED]' },
  { re: /\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b/g, replacement: '[REDACTED]' },
];

function getHeader(headers, name) {
  if (!headers) return undefined;
  if (typeof headers.get === 'function') {
    return headers.get(name) ?? headers.get(name.toLowerCase());
  }
  const target = name.toLowerCase();
  for (const key of Object.keys(headers)) {
    if (key.toLowerCase() === target) {
      return headers[key];
    }
  }
  return undefined;
}

export function sanitizeRequestId(rawId) {
  if (typeof rawId !== 'string') return null;
  const trimmed = rawId.trim();
  if (!REQUEST_ID_RE.test(trimmed)) return null;
  return trimmed;
}

export function formatRetryAfterDuration(retryAfter) {
  if (retryAfter === null || retryAfter === undefined || retryAfter === '') {
    return null;
  }
  const total = Number(retryAfter);
  if (!Number.isFinite(total) || total <= 0) {
    return null;
  }
  const rounded = Math.ceil(total);
  if (rounded < 60) {
    return `${rounded} second${rounded === 1 ? '' : 's'}`;
  }
  const mins = Math.floor(rounded / 60);
  const secs = rounded % 60;
  const minLabel = `${mins} minute${mins === 1 ? '' : 's'}`;
  if (secs === 0) {
    return minLabel;
  }
  return `${minLabel} and ${secs} second${secs === 1 ? '' : 's'}`;
}

export function formatRateLimitMessage(retryAfter) {
  const duration = formatRetryAfterDuration(retryAfter);
  if (!duration) {
    return DEFAULT_RATE_LIMIT_MESSAGE;
  }
  return `Too many requests. Please try again in ${duration}.`;
}

export function formatServiceBusyMessage() {
  return SERVICE_BUSY_MESSAGE;
}

function scrubTokens(text) {
  let result = text;
  for (const { re, replacement } of TOKEN_PATTERNS) {
    result = result.replace(re, replacement);
  }
  return result;
}

function sanitizeMessageText(raw) {
  if (typeof raw !== 'string') return DEFAULT_ERROR_MESSAGE;
  const trimmed = raw.trim();
  if (!trimmed) return DEFAULT_ERROR_MESSAGE;

  if (HTML_DOC_RE.test(trimmed)) {
    return DEFAULT_ERROR_MESSAGE;
  }

  // Strip stack traces while preserving a clean leading line if one exists.
  const lines = trimmed.split(/\r?\n/);
  const cleanLines = [];
  for (const line of lines) {
    if (STACK_LINE_RE.test(line)) break;
    if (STACK_START_RE.test(line)) break;
    cleanLines.push(line);
  }

  let cleaned = cleanLines.join(' ').trim();
  if (!cleaned) {
    return DEFAULT_ERROR_MESSAGE;
  }

  cleaned = cleaned.replace(HTML_TAG_RE, '').trim();
  if (!cleaned) {
    return DEFAULT_ERROR_MESSAGE;
  }

  cleaned = scrubTokens(cleaned).replace(/\s+/g, ' ').trim();
  if (!cleaned) {
    return DEFAULT_ERROR_MESSAGE;
  }

  if (cleaned.length > MAX_MESSAGE_LENGTH) {
    cleaned = `${cleaned.slice(0, MAX_MESSAGE_LENGTH - 3).trimEnd()}...`;
  }

  return cleaned;
}

export function getSafeErrorMessage(error) {
  if (!error) {
    return { message: DEFAULT_ERROR_MESSAGE, requestId: null };
  }

  if (typeof error === 'string') {
    return { message: sanitizeMessageText(error), requestId: null };
  }

  const rawRequestId =
    error.requestId ??
    error.request_id ??
    getHeader(error.response?.headers, 'x-request-id') ??
    error.response?.data?.request_id;
  const requestId = sanitizeRequestId(rawRequestId);

  const rawMessage =
    (typeof error.message === 'string' && error.message) ||
    (typeof error.error === 'string' && error.error) ||
    (typeof error.response?.data?.error === 'string' && error.response.data.error) ||
    (typeof error.response?.data?.message === 'string' && error.response.data.message) ||
    '';

  return {
    message: sanitizeMessageText(rawMessage),
    requestId,
  };
}

export function formatColdStartStatus(attempt, maxAttempts) {
  const numAttempt = Number(attempt);
  const numMax = Number(maxAttempts);
  if (
    Number.isFinite(numAttempt) &&
    Number.isFinite(numMax) &&
    numMax > 1 &&
    numAttempt >= 1
  ) {
    const safeMax = Math.floor(numMax);
    const safeAttempt = Math.min(safeMax, Math.max(1, Math.floor(numAttempt)));
    return `${COLD_START_MESSAGE} (Attempt ${safeAttempt} of ${safeMax})`;
  }
  return COLD_START_MESSAGE;
}
