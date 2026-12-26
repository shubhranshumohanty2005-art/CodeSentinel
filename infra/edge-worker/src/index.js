// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

/**
 * CodeSentinel Cloudflare Worker edge proxy & lightweight firewall.
 *
 * Free-tier budget: 100,000 req/day, 10 ms CPU/req, 128 MB RAM.
 * Responsibilities:
 * - Proxy only `/api/*` requests to configured origin list (404 JSON elsewhere).
 * - Strict CORS handling for ALLOWED_ORIGINS (204 preflight + exposed headers).
 * - Request ID propagation/injection (`X-Request-ID`).
 * - Firewall checks: optional geo/ASN (off by default), bad/empty UA (403),
 *   path/query injection & traversal patterns (400), >2 MB Content-Length (413),
 *   and loose per-IP in-isolate sliding window rate limit (429).
 *   Note: Worker isolates are ephemeral per PoP; for strict global enforcement,
 *   add a Cloudflare zone-level rate-limit rule (1 free rule with custom domain)
 *   in addition to Django/Redis throttling at the origin.
 * - Hidden-origin header injection (`X-Edge-Secret` from env secret binding).
 * - 30s edge caching for `GET /api/health` (skipped for `?deep=true`).
 * - Single retry on timeout/5xx for idempotent GET/HEAD only (never POST/PUT/PATCH/DELETE).
 * - Zero-buffer SSE passthrough (`text/event-stream`).
 * - Clean `503` JSON with `Retry-After: 15` when origin times out or wakes from sleep.
 */

const DEFAULT_ORIGINS = ['https://codesentinel-1-w52d.onrender.com'];
const DEFAULT_ALLOWED_ORIGINS = ['https://code-sentinel-seven.vercel.app'];
const DEFAULT_RATE_LIMIT_PER_MIN = 120;
const DEFAULT_MAX_BODY_BYTES = 2 * 1024 * 1024;
const DEFAULT_HEALTH_TTL_SEC = 30;
const DEFAULT_ORIGIN_TIMEOUT_MS = 15000;
const RATE_WINDOW_MS = 60_000;
const MAX_RATE_KEYS = 4096;

const EXPOSED_HEADERS = [
  'X-RateLimit-Limit',
  'X-RateLimit-Remaining',
  'X-RateLimit-Reset',
  'Retry-After',
  'X-Request-ID',
  'X-Integrity-Token',
].join(', ');

const ALLOW_METHODS = 'GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS';
const ALLOW_HEADERS = [
  'Accept',
  'Accept-Encoding',
  'Authorization',
  'Content-Type',
  'If-None-Match',
  'Origin',
  'User-Agent',
  'X-CSRFToken',
  'X-Integrity-Token',
  'X-Request-ID',
  'X-Requested-With',
].join(', ');

const BLOCKED_UA_SUBSTRINGS = [
  'sqlmap',
  'nikto',
  'nmap',
  'masscan',
  'zgrab',
  'dirbuster',
  'acunetix',
];

const INJECTION_PATTERNS = [
  '../',
  '%2e%2e',
  '\0',
  '%00',
  'union+select',
  'union%20select',
  'union select',
  '<script',
  '%3cscript',
];

const REQUEST_ID_RE = /^[a-zA-Z0-9._-]{8,64}$/;
const IDEMPOTENT_METHODS = new Set(['GET', 'HEAD']);

// In-isolate sliding window store (ephemeral per PoP / isolate lifecycle)
const _rateHits = new Map();

/** Clear in-isolate rate-limit state (for unit tests). */
export function resetEdgeRateLimiter() {
  _rateHits.clear();
}

function stripTrailingSlashes(raw) {
  const s = String(raw).trim();
  let end = s.length;
  while (end > 0 && s.charCodeAt(end - 1) === 47) {
    end -= 1;
  }
  return end === s.length ? s : s.slice(0, end);
}

function parseOrigins(raw) {
  if (Array.isArray(raw)) {
    const cleaned = raw.map(stripTrailingSlashes).filter(Boolean);
    return cleaned.length > 0 ? cleaned : DEFAULT_ORIGINS;
  }
  if (typeof raw === 'string' && raw.trim()) {
    const trimmed = raw.trim();
    if (trimmed.startsWith('[')) {
      try {
        const parsed = JSON.parse(trimmed);
        if (Array.isArray(parsed)) {
          return parseOrigins(parsed);
        }
      } catch {
        // Fall through to comma-separated parsing
      }
    }
    const parts = trimmed.split(',').map(stripTrailingSlashes).filter(Boolean);
    if (parts.length > 0) return parts;
  }
  return DEFAULT_ORIGINS;
}

function parseAllowedOrigins(raw) {
  if (Array.isArray(raw)) {
    const cleaned = raw.map(stripTrailingSlashes).filter(Boolean);
    return cleaned.length > 0 ? cleaned : DEFAULT_ALLOWED_ORIGINS;
  }
  if (typeof raw === 'string' && raw.trim()) {
    const parts = raw.split(',').map(stripTrailingSlashes).filter(Boolean);
    return parts.length > 0 ? parts : DEFAULT_ALLOWED_ORIGINS;
  }
  return DEFAULT_ALLOWED_ORIGINS;
}

function parsePositiveInt(raw, fallback) {
  const n = Number.parseInt(String(raw ?? ''), 10);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

function parseCsvSet(raw, transform = (v) => v) {
  if (!raw || typeof raw !== 'string') return null;
  const items = raw
    .split(',')
    .map((item) => transform(item.trim()))
    .filter(Boolean);
  return items.length > 0 ? new Set(items) : null;
}

function resolveRequestId(incoming) {
  const candidate = (incoming || '').trim();
  if (REQUEST_ID_RE.test(candidate)) return candidate;
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  const rand = Math.floor(Math.random() * 0xffffffff).toString(16).padStart(8, '0');
  return `cs-${Date.now().toString(16)}-${rand}`;
}

function getCorsHeaders(requestOrigin, allowedOrigins) {
  if (!requestOrigin) return {};
  const normalized = requestOrigin.trim().replace(/\/+$/, '');
  if (!allowedOrigins.includes(normalized)) return {};
  return {
    'Access-Control-Allow-Origin': normalized,
    'Access-Control-Allow-Credentials': 'true',
    'Access-Control-Expose-Headers': EXPOSED_HEADERS,
    Vary: 'Origin',
  };
}

function applyResponseHeaders(headers, { requestId, corsHeaders, rateMeta }) {
  headers.set('X-Request-ID', requestId);
  for (const [k, v] of Object.entries(corsHeaders)) {
    headers.set(k, v);
  }
  if (rateMeta) {
    headers.set('X-RateLimit-Limit', String(rateMeta.limit));
    headers.set('X-RateLimit-Remaining', String(rateMeta.remaining));
    headers.set('X-RateLimit-Reset', String(rateMeta.resetEpochSec));
  }
}

function jsonResponse(payload, status, { requestId, corsHeaders = {}, extraHeaders = {}, rateMeta = null } = {}) {
  const headers = new Headers({
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
  });
  for (const [k, v] of Object.entries(extraHeaders)) {
    headers.set(k, v);
  }
  applyResponseHeaders(headers, { requestId, corsHeaders, rateMeta });
  return new Response(JSON.stringify(payload), { status, headers });
}

function isBlockedUserAgent(ua) {
  if (!ua || !ua.trim()) return true;
  const lower = ua.toLowerCase();
  return BLOCKED_UA_SUBSTRINGS.some((needle) => lower.includes(needle));
}

function hasInjectionPattern(rawUrl, url) {
  let rawTail = '';
  const schemeIdx = rawUrl.indexOf('://');
  if (schemeIdx !== -1) {
    const pathIdx = rawUrl.indexOf('/', schemeIdx + 3);
    rawTail = pathIdx !== -1 ? rawUrl.slice(pathIdx).toLowerCase() : '/';
  } else {
    rawTail = rawUrl.toLowerCase();
  }
  const parsedTail = `${url.pathname}${url.search}`.toLowerCase();
  let decodedTail = '';
  try {
    decodedTail = decodeURIComponent(rawTail).toLowerCase();
  } catch {
    // Malformed percent-encoding is suspicious; inspect raw strings only
    decodedTail = rawTail;
  }
  return INJECTION_PATTERNS.some(
    (pattern) =>
      rawTail.includes(pattern) ||
      parsedTail.includes(pattern) ||
      decodedTail.includes(pattern)
  );
}

function isGeoOrAsnBlocked(request, env) {
  const cf = request.cf;
  if (!cf) return false;
  const blockedCountries = parseCsvSet(env?.BLOCKED_COUNTRIES, (v) => v.toUpperCase());
  if (blockedCountries && cf.country && blockedCountries.has(String(cf.country).toUpperCase())) {
    return true;
  }
  const blockedAsns = parseCsvSet(env?.BLOCKED_ASNS, (v) => v.replace(/^AS/i, ''));
  if (blockedAsns && cf.asn !== undefined && cf.asn !== null && blockedAsns.has(String(cf.asn))) {
    return true;
  }
  return false;
}

function pruneRateHits(now) {
  if (_rateHits.size <= MAX_RATE_KEYS) return;
  const cutoff = now - RATE_WINDOW_MS;
  for (const [key, timestamps] of _rateHits) {
    if (timestamps.length === 0 || timestamps[timestamps.length - 1] <= cutoff) {
      _rateHits.delete(key);
    }
  }
  if (_rateHits.size > MAX_RATE_KEYS) {
    const excess = _rateHits.size - MAX_RATE_KEYS;
    let removed = 0;
    for (const key of _rateHits.keys()) {
      _rateHits.delete(key);
      removed += 1;
      if (removed >= excess) break;
    }
  }
}

function checkEdgeRateLimit(clientIp, limit, now = Date.now()) {
  pruneRateHits(now);
  const cutoff = now - RATE_WINDOW_MS;
  const existing = _rateHits.get(clientIp) || [];
  const active = existing.filter((ts) => ts > cutoff);

  const resetEpochSec = active.length > 0
    ? Math.ceil((active[0] + RATE_WINDOW_MS) / 1000)
    : Math.ceil((now + RATE_WINDOW_MS) / 1000);

  if (active.length >= limit) {
    const retryAfter = Math.max(1, Math.ceil((active[0] + RATE_WINDOW_MS - now) / 1000));
    _rateHits.set(clientIp, active);
    return {
      allowed: false,
      retryAfter,
      limit,
      remaining: 0,
      resetEpochSec,
    };
  }

  active.push(now);
  _rateHits.set(clientIp, active);
  return {
    allowed: true,
    retryAfter: 0,
    limit,
    remaining: Math.max(0, limit - active.length),
    resetEpochSec,
  };
}

function isCacheableHealthRequest(method, url) {
  if (method !== 'GET') return false;
  const normalizedPath = url.pathname.replace(/\/+$/, '');
  if (normalizedPath !== '/api/health') return false;
  const deep = (url.searchParams.get('deep') || '').toLowerCase();
  return deep !== 'true';
}

function getDefaultCache() {
  try {
    if (typeof caches !== 'undefined' && caches && caches.default) {
      return caches.default;
    }
  } catch {
    return null;
  }
  return null;
}

function buildUpstreamHeaders(request, env, requestId) {
  const headers = new Headers(request.headers);
  // Strip any client-supplied X-Edge-Secret so only this Worker can assert origin trust
  headers.delete('X-Edge-Secret');
  headers.delete('x-edge-secret');
  headers.delete('Host');
  headers.set('X-Request-ID', requestId);

  const edgeSecret = typeof env?.EDGE_ORIGIN_SECRET === 'string' ? env.EDGE_ORIGIN_SECRET.trim() : '';
  if (edgeSecret) {
    headers.set('X-Edge-Secret', edgeSecret);
  }

  const cfIp = request.headers.get('CF-Connecting-IP');
  if (cfIp && cfIp.trim()) {
    headers.set('CF-Connecting-IP', cfIp.trim());
  }

  return headers;
}

async function fetchWithTimeout(url, init, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(new Error('Origin timeout')), timeoutMs);
  try {
    const response = await fetch(url, { ...init, signal: controller.signal });
    // Clear immediately once response headers arrive so SSE streams are never aborted mid-stream
    clearTimeout(timer);
    return response;
  } catch (err) {
    clearTimeout(timer);
    throw err;
  }
}

async function fetchOriginWithPolicy(upstreamUrl, init, method, timeoutMs) {
  const canRetry = IDEMPOTENT_METHODS.has(method);
  const maxAttempts = canRetry ? 2 : 1;
  let lastError = null;
  let lastResponse = null;

  for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
    try {
      const response = await fetchWithTimeout(upstreamUrl, init, timeoutMs);
      if (response.status >= 500 && canRetry && attempt < maxAttempts) {
        // Release body before retrying
        response.body?.cancel?.().catch(() => {});
        lastResponse = response;
        continue;
      }
      return { response, error: null };
    } catch (err) {
      lastError = err;
      if (!canRetry || attempt >= maxAttempts) {
        break;
      }
    }
  }

  return { response: lastResponse, error: lastError };
}

function originUnavailableResponse({ requestId, corsHeaders, rateMeta }) {
  return jsonResponse(
    {
      error: true,
      code: 'ORIGIN_UNAVAILABLE',
      message: 'Backend service is waking up or temporarily unavailable. Please retry shortly.',
      retry_after: 15,
      status_code: 503,
    },
    503,
    {
      requestId,
      corsHeaders,
      rateMeta,
      extraHeaders: { 'Retry-After': '15' },
    }
  );
}

export default {
  async fetch(request, env = {}, ctx = null) {
    const url = new URL(request.url);
    const method = request.method.toUpperCase();
    const requestId = resolveRequestId(request.headers.get('X-Request-ID'));
    const allowedOrigins = parseAllowedOrigins(env.ALLOWED_ORIGINS);
    const requestOrigin = request.headers.get('Origin') || '';
    const corsHeaders = getCorsHeaders(requestOrigin, allowedOrigins);

    // 1. Only handle /api/* paths (also preserve raw /api/ check so /api/../etc/passwd hits the 400 firewall rule)
    const rawPathStartsWithApi = /^https?:\/\/[^/]+\/api\//i.test(request.url);
    if (!url.pathname.startsWith('/api/') && !rawPathStartsWithApi) {
      return jsonResponse(
        {
          error: true,
          code: 'NOT_FOUND',
          message: 'Not found.',
          status_code: 404,
        },
        404,
        { requestId, corsHeaders }
      );
    }

    // 2. Answer CORS preflight cleanly
    if (method === 'OPTIONS') {
      if (requestOrigin && !corsHeaders['Access-Control-Allow-Origin']) {
        return jsonResponse(
          {
            error: true,
            code: 'CORS_ORIGIN_DENIED',
            message: 'Origin not allowed.',
            status_code: 403,
          },
          403,
          { requestId }
        );
      }
      const preflightHeaders = new Headers({
        'Access-Control-Allow-Methods': ALLOW_METHODS,
        'Access-Control-Allow-Headers': ALLOW_HEADERS,
        'Access-Control-Max-Age': '86400',
        'X-Request-ID': requestId,
        ...corsHeaders,
      });
      return new Response(null, { status: 204, headers: preflightHeaders });
    }

    // 3. Optional geo / ASN firewall rules (OFF by default)
    if (isGeoOrAsnBlocked(request, env)) {
      return jsonResponse(
        {
          error: true,
          code: 'FORBIDDEN_REGION',
          message: 'Access denied by edge policy.',
          status_code: 403,
        },
        403,
        { requestId, corsHeaders }
      );
    }

    // 4. Block known scanners and empty User-Agents on /api/*
    const userAgent = request.headers.get('User-Agent') || '';
    if (isBlockedUserAgent(userAgent)) {
      return jsonResponse(
        {
          error: true,
          code: 'FORBIDDEN_CLIENT',
          message: 'Request blocked by edge firewall.',
          status_code: 403,
        },
        403,
        { requestId, corsHeaders }
      );
    }

    // 5. Block obvious traversal / injection patterns in path & query string
    if (hasInjectionPattern(request.url, url)) {
      return jsonResponse(
        {
          error: true,
          code: 'BAD_REQUEST',
          message: 'Request blocked by edge firewall.',
          status_code: 400,
        },
        400,
        { requestId, corsHeaders }
      );
    }

    // 6. Enforce max request body size (2 MB default via Content-Length)
    const maxBodyBytes = parsePositiveInt(env.MAX_BODY_BYTES, DEFAULT_MAX_BODY_BYTES);
    const contentLengthRaw = request.headers.get('Content-Length');
    if (contentLengthRaw !== null) {
      const contentLength = Number.parseInt(contentLengthRaw, 10);
      if (Number.isFinite(contentLength) && contentLength > maxBodyBytes) {
        return jsonResponse(
          {
            error: true,
            code: 'PAYLOAD_TOO_LARGE',
            message: 'Request payload exceeds maximum allowed size.',
            status_code: 413,
          },
          413,
          { requestId, corsHeaders }
        );
      }
    }

    // 7. Loose per-IP edge rate limit (in-isolate sliding counter; ephemeral per PoP)
    const rateLimitPerMin = parsePositiveInt(env.EDGE_RATE_LIMIT_PER_MIN, DEFAULT_RATE_LIMIT_PER_MIN);
    const clientIp = (request.headers.get('CF-Connecting-IP') || 'unknown').trim() || 'unknown';
    const rateMeta = checkEdgeRateLimit(clientIp, rateLimitPerMin);
    if (!rateMeta.allowed) {
      return jsonResponse(
        {
          error: true,
          code: 'RATE_LIMITED',
          message: `Edge rate limit exceeded. Try again in ${rateMeta.retryAfter} seconds.`,
          retry_after: rateMeta.retryAfter,
          status_code: 429,
        },
        429,
        {
          requestId,
          corsHeaders,
          rateMeta,
          extraHeaders: { 'Retry-After': String(rateMeta.retryAfter) },
        }
      );
    }

    // 8. Check 30s edge cache for GET /api/health (without ?deep=true)
    const cacheableHealth = isCacheableHealthRequest(method, url);
    const healthTtlSec = parsePositiveInt(env.HEALTH_CACHE_TTL_SEC, DEFAULT_HEALTH_TTL_SEC);
    const edgeCache = cacheableHealth ? getDefaultCache() : null;
    const cacheKey = cacheableHealth ? new Request(`${url.origin}/api/health`, { method: 'GET' }) : null;

    if (edgeCache && cacheKey) {
      try {
        const cached = await edgeCache.match(cacheKey);
        if (cached) {
          const hitHeaders = new Headers(cached.headers);
          hitHeaders.set('X-Cache-Status', 'HIT');
          applyResponseHeaders(hitHeaders, { requestId, corsHeaders, rateMeta });
          return new Response(cached.body, {
            status: cached.status,
            statusText: cached.statusText,
            headers: hitHeaders,
          });
        }
      } catch {
        // Cache API unavailable or errored; proceed to origin
      }
    }

    // 9. Build upstream request targeting configured origin list
    const origins = parseOrigins(env.ORIGINS);
    const originBase = origins[0];
    const upstreamUrl = `${originBase}${url.pathname}${url.search}`;
    const upstreamHeaders = buildUpstreamHeaders(request, env, requestId);
    const timeoutMs = parsePositiveInt(env.ORIGIN_TIMEOUT_MS, DEFAULT_ORIGIN_TIMEOUT_MS);
    const fetchInit = {
      method,
      headers: upstreamHeaders,
      redirect: 'manual',
    };
    if (method !== 'GET' && method !== 'HEAD') {
      fetchInit.body = request.body;
    }

    const { response: upstream, error } = await fetchOriginWithPolicy(
      upstreamUrl,
      fetchInit,
      method,
      timeoutMs
    );

    if (!upstream || error) {
      return originUnavailableResponse({ requestId, corsHeaders, rateMeta });
    }

    const upstreamContentType = (upstream.headers.get('Content-Type') || '').toLowerCase();

    // Never leak HTML error pages from a waking/failing origin
    if (upstream.status >= 500 && upstreamContentType.includes('text/html')) {
      upstream.body?.cancel?.().catch(() => {});
      return originUnavailableResponse({ requestId, corsHeaders, rateMeta });
    }

    // 10. SSE streaming passthrough (zero buffering)
    if (upstreamContentType.includes('text/event-stream')) {
      const sseHeaders = new Headers(upstream.headers);
      sseHeaders.set('X-Accel-Buffering', 'no');
      sseHeaders.set('Cache-Control', 'no-cache');
      applyResponseHeaders(sseHeaders, { requestId, corsHeaders, rateMeta });
      return new Response(upstream.body, {
        status: upstream.status,
        statusText: upstream.statusText,
        headers: sseHeaders,
      });
    }

    // 11. Standard response headers (+ health cache store on 200)
    const responseHeaders = new Headers(upstream.headers);
    if (cacheableHealth) {
      responseHeaders.set('X-Cache-Status', 'MISS');
      responseHeaders.set('Cache-Control', `public, max-age=${healthTtlSec}`);
    }
    applyResponseHeaders(responseHeaders, { requestId, corsHeaders, rateMeta });

    const clientResponse = new Response(upstream.body, {
      status: upstream.status,
      statusText: upstream.statusText,
      headers: responseHeaders,
    });

    if (edgeCache && cacheKey && upstream.status === 200) {
      try {
        const toCache = clientResponse.clone();
        const putPromise = edgeCache.put(cacheKey, toCache).catch(() => {});
        if (ctx && typeof ctx.waitUntil === 'function') {
          ctx.waitUntil(putPromise);
        } else {
          await putPromise;
        }
      } catch {
        // Ignore cache write errors
      }
    }

    return clientResponse;
  },
};
