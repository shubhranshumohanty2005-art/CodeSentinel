#!/usr/bin/env node
// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

'use strict'

/**
 * CodeSentinel — Multi-Tier Rate Limit Verification Script
 *
 * Pure Node 20+ (CommonJS, zero external dependencies).
 * Uses built-in `fetch`, `crypto`, and `AbortSignal.timeout`.
 *
 * Usage:
 *   node scripts/test-rate-limit.js [baseUrl] [--allow-prod] [--include-expensive] [--assert]
 *
 * Environment variables:
 *   BASE_URL             Target API origin (default: http://localhost:8000)
 *   TEST_AUTH_TOKEN      Optional Firebase ID token for GLOBAL/EXPENSIVE checks (never printed)
 *   WEBHOOK_SECRET       Optional GitHub webhook HMAC-SHA256 secret (never printed)
 *   RL_PUBLIC_PER_MIN    Expected PUBLIC tier cap (default: 60)
 *   RL_AUTH_PER_MIN      Expected AUTH tier cap (default: 5)
 *   RL_WEBHOOK_PER_MIN   Expected WEBHOOK tier cap (default: 30)
 *   RL_GLOBAL_PER_MIN    Expected GLOBAL tier cap (default: 100)
 *   RL_EXPENSIVE_PER_MIN Expected EXPENSIVE tier cap (default: 8)
 */

const crypto = require('node:crypto')

const PROTECTED_PROD_HOSTS = [
  'codesentinel-1-w52d.onrender.com',
  'code-sentinel-seven.vercel.app',
]

const REQUEST_TIMEOUT_MS = 10000

const DEFAULT_LIMITS = Object.freeze({
  public: 60,
  auth: 5,
  webhook: 30,
  global: 100,
  expensive: 8,
})

const WEBHOOK_TOLERANCE = 5

const RATE_LIMIT_HEADERS = [
  'retry-after',
  'x-ratelimit-limit',
  'x-ratelimit-remaining',
  'x-ratelimit-reset',
]

const parsePositiveInt = (raw, fallback) => {
  const n = Number.parseInt(String(raw ?? ''), 10)
  return Number.isFinite(n) && n > 0 ? n : fallback
}

const parseHeaderInt = (raw) => {
  if (raw === undefined || raw === null || String(raw).trim() === '') {
    return null
  }
  const n = Number.parseInt(String(raw).trim(), 10)
  return Number.isFinite(n) && n >= 0 ? n : null
}

const parseArgs = (argv) => {
  const flags = new Set()
  const positional = []

  for (const arg of argv) {
    if (arg.startsWith('--')) {
      flags.add(arg)
    } else if (arg === '-h') {
      flags.add('--help')
    } else {
      positional.push(arg)
    }
  }

  return {
    baseUrlInput: positional[0] || process.env.BASE_URL || 'http://localhost:8000',
    allowProd: flags.has('--allow-prod'),
    includeExpensive: flags.has('--include-expensive'),
    assertMode: flags.has('--assert'),
    help: flags.has('--help'),
  }
}

const printUsage = () => {
  console.log(`Usage: node scripts/test-rate-limit.js [baseUrl] [options]

Options:
  --allow-prod          Permit running bursts against production hosts (free-tier guard)
  --include-expensive   Include authenticated POST /api/pr-review/analyze/ burst
                        (requires TEST_AUTH_TOKEN)
  --assert              Exit non-zero if a tier assertion or security probe fails
  --help, -h            Show this help text

Tier assertions (--assert):
  PUBLIC / GLOBAL       In-process per-worker counter (2 Gunicorn workers, 0 steady-state
                        Redis commands); pass when 429 occurs at <= 2x reported or configured limit
  AUTH                  Redis-backed fail-closed; expect 429 by #limit+1 (#6 for limit 5) and
                        fail on any 503 (store outage) or missing 429
  WEBHOOK:probe         Expect 401 (unsigned) or 202 (signed)
  WEBHOOK:burst/signed  Expect 429 near #limit (<= limit+5, e.g. #25-#35 for limit 30);
                        flags X-RateLimit-Remaining==X-RateLimit-Limit as FAIL-OPEN(STORE)
  GLOBAL:unauth         Expect 401 without bearer token
  EXPENSIVE:unauth      Expect 401 without bearer token

Environment variables:
  BASE_URL              Default base URL when CLI arg is omitted (http://localhost:8000)
  TEST_AUTH_TOKEN       Optional bearer token for authenticated GLOBAL/EXPENSIVE checks
  WEBHOOK_SECRET        Optional HMAC-SHA256 secret for signed WEBHOOK burst tests
  RL_PUBLIC_PER_MIN     Expected PUBLIC cap (default: 60)
  RL_AUTH_PER_MIN       Expected AUTH cap (default: 5)
  RL_WEBHOOK_PER_MIN    Expected WEBHOOK cap (default: 30)
  RL_GLOBAL_PER_MIN     Expected GLOBAL cap (default: 100)
  RL_EXPENSIVE_PER_MIN  Expected EXPENSIVE cap (default: 8)`)
}

const normalizeBaseUrl = (input) => {
  let parsed
  try {
    parsed = new URL(input)
  } catch {
    throw new Error(`Invalid base URL: ${input}`)
  }

  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error(`Unsupported protocol "${parsed.protocol}". Use http:// or https://`)
  }

  const trimmedPath = parsed.pathname.replace(/\/+$/, '')
  return {
    baseUrl: `${parsed.origin}${trimmedPath}`,
    hostname: parsed.hostname.toLowerCase(),
  }
}

const isProtectedProdHost = (hostname) =>
  PROTECTED_PROD_HOSTS.some(
    (prodHost) => hostname === prodHost || hostname.endsWith(`.${prodHost}`),
  )

const extractRateLimitHeaders = (headers) => {
  const captured = {}
  for (const name of RATE_LIMIT_HEADERS) {
    const value = headers.get(name)
    if (value !== null) {
      captured[name] = value
    }
  }
  return captured
}

const sendRequest = async ({ url, method, headers = {}, body = undefined }) => {
  try {
    const response = await fetch(url, {
      method,
      headers,
      body,
      redirect: 'manual',
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    })
    // Drain body so sockets are reused cleanly
    await response.arrayBuffer().catch(() => null)
    return {
      status: response.status,
      headers: extractRateLimitHeaders(response.headers),
    }
  } catch (err) {
    return {
      status: 'ERR',
      headers: {},
      error: err?.name === 'TimeoutError' ? 'timeout' : String(err?.message || err),
    }
  }
}

const formatDistribution = (counts) =>
  Object.entries(counts)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([status, count]) => `${status}:${count}`)
    .join(', ')

const formatHeaders = (headers = {}) => {
  const parts = []
  if (headers['retry-after'] !== undefined) {
    parts.push(`Retry-After=${headers['retry-after']}`)
  }
  if (headers['x-ratelimit-limit'] !== undefined) {
    parts.push(`X-RateLimit-Limit=${headers['x-ratelimit-limit']}`)
  }
  if (headers['x-ratelimit-remaining'] !== undefined) {
    parts.push(`X-RateLimit-Remaining=${headers['x-ratelimit-remaining']}`)
  }
  if (headers['x-ratelimit-reset'] !== undefined) {
    parts.push(`X-RateLimit-Reset=${headers['x-ratelimit-reset']}`)
  }
  return parts.length > 0 ? parts.join(', ') : '(none)'
}

const isFailOpenSignature = (headers = {}) => {
  const limit = parseHeaderInt(headers['x-ratelimit-limit'])
  const remaining = parseHeaderInt(headers['x-ratelimit-remaining'])
  return limit !== null && remaining !== null && limit > 0 && remaining === limit
}

const isAllNetworkErrors = (counts = {}) => {
  const keys = Object.keys(counts)
  return keys.length > 0 && keys.every((k) => k === 'ERR')
}

const evaluateWebhookProbe = ({ status, signed = false }) => {
  const expected = signed ? 202 : 401
  if (status === expected) {
    return { passed: true, note: 'PROBE-OK', detail: null }
  }
  if (!signed && status === 503) {
    return {
      passed: false,
      note: 'UNCONFIGURED',
      detail: 'Unsigned webhook probe returned 503 (expected 401; GITHUB_WEBHOOK_SECRET may be unset or service unavailable).',
    }
  }
  return {
    passed: false,
    note: 'UNEXPECTED',
    detail: `Webhook probe returned ${status} (expected ${expected} for ${signed ? 'signed' : 'unsigned'} request).`,
  }
}

const evaluateAuthProbe = ({ status }) => {
  const passed = status === 401
  return {
    passed,
    note: passed ? '401-OK' : 'UNEXPECTED',
    detail: passed ? null : `Unauthenticated probe returned ${status} (expected 401).`,
  }
}

const evaluateTierResult = (result, options = {}) => {
  const counts = result.counts || {}
  const sampleHeaders = result.sampleHeaders || {}
  const sent = result.sent ?? Object.values(counts).reduce((sum, n) => sum + n, 0)
  const first429 = result.first429 ?? null
  const tier = result.tier || ''
  const count503 = counts['503'] || 0

  if (isAllNetworkErrors(counts)) {
    const errLabel = result.lastError || 'network'
    return {
      passed: false,
      note: `ERR(${errLabel})`,
      detail: `All ${sent} requests failed (${errLabel}).`,
    }
  }

  // PUBLIC and GLOBAL use per-worker in-process fixed-window counters (2 Gunicorn workers).
  if (tier === 'PUBLIC' || tier === 'GLOBAL') {
    const fallbackLimit = tier === 'PUBLIC' ? DEFAULT_LIMITS.public : DEFAULT_LIMITS.global
    const configuredLimit = parsePositiveInt(options.limit, fallbackLimit)
    const reportedLimit = parseHeaderInt(sampleHeaders['x-ratelimit-limit'])
    const maxAllowedByReported =
      reportedLimit !== null && reportedLimit > 0 ? 2 * reportedLimit : null
    const maxAllowedByConfigured = 2 * configuredLimit
    const maxAcceptable = Math.max(maxAllowedByReported ?? 0, maxAllowedByConfigured)

    if (first429 !== null) {
      const withinReported = maxAllowedByReported !== null && first429 <= maxAllowedByReported
      const withinConfigured = first429 <= maxAllowedByConfigured
      if (withinReported || withinConfigured) {
        return {
          passed: true,
          note: 'PASS',
          detail: null,
        }
      }
      return {
        passed: false,
        note: '429-LATE',
        detail: `${tier} first 429 at #${first429} exceeded 2x limit bound (#${maxAcceptable}; reported=${reportedLimit ?? 'n/a'}, configured=${configuredLimit}).`,
      }
    }

    if (count503 > 0) {
      return {
        passed: false,
        note: 'STORE-503',
        detail: `${tier} returned 503 (${count503}/${sent}) without any 429.`,
      }
    }

    return {
      passed: false,
      note: 'NO-429',
      detail: `${tier} sent ${sent} requests without triggering 429 (expected <= #${maxAcceptable}).`,
    }
  }

  // AUTH is Redis-backed and fails closed with 503 when Redis is unreachable.
  if (tier === 'AUTH') {
    const configuredLimit = parsePositiveInt(options.limit, DEFAULT_LIMITS.auth)
    const expectedFirst429 = configuredLimit + 1

    if (count503 > 0) {
      return {
        passed: false,
        note: 'STORE-503',
        detail: `AUTH returned 503 (${count503}/${sent}) — fail-closed rate-limit store outage (Redis unreachable or unhealthy).`,
      }
    }

    if (first429 === null) {
      return {
        passed: false,
        note: 'NO-429',
        detail: `AUTH sent ${sent} requests with no 429 (expected #${expectedFirst429} for limit ${configuredLimit}).`,
      }
    }

    if (first429 === expectedFirst429) {
      return { passed: true, note: 'PASS', detail: null }
    }

    if (first429 < expectedFirst429) {
      return {
        passed: true,
        note: 'PASS(WARM)',
        detail: `AUTH first 429 at #${first429} (earlier than #${expectedFirst429}; prior hits likely in sliding window).`,
      }
    }

    return {
      passed: false,
      note: '429-LATE',
      detail: `AUTH first 429 at #${first429}, later than expected #${expectedFirst429} (limit ${configuredLimit} + 1).`,
    }
  }

  // WEBHOOK is Redis-backed and fails open when Redis is unreachable.
  if (tier === 'WEBHOOK:burst' || tier === 'WEBHOOK:signed') {
    const signed = tier === 'WEBHOOK:signed' || Boolean(options.signed)
    const configuredLimit = parsePositiveInt(options.limit, DEFAULT_LIMITS.webhook)
    const tolerance = parsePositiveInt(options.tolerance, WEBHOOK_TOLERANCE)
    const minExpected = Math.max(1, configuredLimit - tolerance)
    const maxAcceptable = configuredLimit + tolerance

    if (first429 !== null) {
      if (first429 <= maxAcceptable) {
        const isWarm = first429 < minExpected
        return {
          passed: true,
          note: isWarm ? 'PASS(WARM)' : 'PASS',
          detail: isWarm
            ? `${tier} first 429 at #${first429} (earlier than #${minExpected}; prior hits likely in sliding window).`
            : null,
        }
      }
      return {
        passed: false,
        note: '429-LATE',
        detail: `${tier} first 429 at #${first429} exceeded #${maxAcceptable} (limit ${configuredLimit} + ${tolerance}).`,
      }
    }

    if (isFailOpenSignature(sampleHeaders)) {
      const lim = sampleHeaders['x-ratelimit-limit']
      const rem = sampleHeaders['x-ratelimit-remaining']
      return {
        passed: false,
        note: 'FAIL-OPEN(STORE)',
        detail: `${tier} returned no 429 with X-RateLimit-Remaining=${rem} equal to X-RateLimit-Limit=${lim} — limiter failed open (Redis likely unreachable).`,
      }
    }

    if (count503 > 0) {
      return {
        passed: false,
        note: 'STORE-503',
        detail: `${tier} returned 503 (${count503}/${sent}) without any 429.`,
      }
    }

    const onlyExpectedStatuses = Object.keys(counts).every((s) =>
      ['401', '429', '503'].includes(s),
    )
    if (!signed && onlyExpectedStatuses) {
      return {
        passed: false,
        note: 'NO-429(AUTH)',
        detail: `${tier} returned only ${formatDistribution(counts)} with no 429.`,
      }
    }

    return {
      passed: false,
      note: signed ? 'NO-429' : 'UNEXPECTED',
      detail: `${tier} returned ${formatDistribution(counts)} with no 429 (expected <= #${maxAcceptable}).`,
    }
  }

  // EXPENSIVE and any other burst tier requiring 429.
  if (count503 > 0 && first429 === null) {
    return {
      passed: false,
      note: 'STORE-503',
      detail: `${tier} returned 503 (${count503}/${sent}) without any 429.`,
    }
  }

  if (first429 !== null) {
    return { passed: true, note: 'PASS', detail: null }
  }

  return {
    passed: false,
    note: 'NO-429',
    detail: `${tier} sent ${sent} requests with no 429.`,
  }
}

const runBurst = async ({
  tier,
  endpoint,
  count,
  makeRequest,
  expect429 = true,
  concurrency = 1,
  limit = undefined,
  signed = false,
}) => {
  const counts = {}
  let first429 = null
  let sample429Headers = null
  let lastHeaders = {}
  let lastError = null
  let nextIndex = 1
  let completed = 0

  const workerCount = Math.max(1, Math.min(count, Math.floor(concurrency) || 1))
  const runWorker = async () => {
    while (nextIndex <= count) {
      const i = nextIndex
      nextIndex += 1
      const spec = makeRequest(i)
      const res = await sendRequest(spec)
      completed += 1
      const key = String(res.status)
      counts[key] = (counts[key] || 0) + 1
      lastHeaders = res.headers

      if (res.status === 429 && first429 === null) {
        first429 = completed
        sample429Headers = res.headers
      }
      if (res.error) {
        lastError = res.error
      }
    }
  }

  await Promise.all(Array.from({ length: workerCount }, () => runWorker()))

  const rawResult = {
    tier,
    endpoint,
    sent: count,
    first429,
    counts,
    sampleHeaders: sample429Headers || lastHeaders,
    lastError,
    expect429,
  }

  const evaluation = expect429
    ? evaluateTierResult(rawResult, { limit, signed })
    : { passed: true, note: 'OK', detail: null }

  return {
    ...rawResult,
    passed: evaluation.passed,
    note: evaluation.note,
    detail: evaluation.detail,
  }
}

const signWebhookPayload = (rawBody, secret) =>
  `sha256=${crypto.createHmac('sha256', secret).update(rawBody, 'utf8').digest('hex')}`

const printSummaryTable = (results) => {
  const columns = [
    { key: 'tier', label: 'Tier', width: 16 },
    { key: 'endpoint', label: 'Endpoint', width: 32 },
    { key: 'sent', label: 'Sent', width: 6 },
    { key: 'first429', label: 'First 429', width: 10 },
    { key: 'dist', label: 'Statuses', width: 22 },
    { key: 'note', label: 'Result', width: 16 },
  ]

  const pad = (val, width) => {
    const s = String(val)
    return s.length >= width ? s : `${s}${' '.repeat(width - s.length)}`
  }

  const headerLine = columns.map((c) => pad(c.label, c.width)).join(' | ')
  const divider = columns.map((c) => '-'.repeat(c.width)).join('-+-')

  console.log('')
  console.log(headerLine)
  console.log(divider)

  for (const r of results) {
    const row = {
      tier: r.tier,
      endpoint: r.endpoint,
      sent: r.sent,
      first429: r.first429 === null ? 'none' : `#${r.first429}`,
      dist: r.distOverride || formatDistribution(r.counts),
      note: r.note,
    }
    console.log(columns.map((c) => pad(row[c.key], c.width)).join(' | '))
  }

  console.log('')
  console.log('Sample rate-limit headers (from first 429, or last response if no 429):')
  for (const r of results) {
    if (r.sent === 0) continue
    console.log(`  ${pad(r.tier, 16)} ${formatHeaders(r.sampleHeaders)}`)
  }

  const notes = results.filter((r) => r.detail)
  if (notes.length > 0) {
    console.log('')
    console.log('Diagnostics:')
    for (const r of notes) {
      console.log(`  ${pad(r.tier, 16)} ${r.detail}`)
    }
  }
  console.log('')
}

const main = async () => {
  const args = parseArgs(process.argv.slice(2))
  if (args.help) {
    printUsage()
    process.exit(0)
  }

  let normalized
  try {
    normalized = normalizeBaseUrl(args.baseUrlInput)
  } catch (err) {
    console.error(`Error: ${err.message}`)
    process.exit(1)
  }

  const { baseUrl, hostname } = normalized
  const isProd = isProtectedProdHost(hostname)

  if (isProd && !args.allowProd) {
    console.error(
      `Refusing to run rate-limit burst against production host "${hostname}" without --allow-prod.`,
    )
    console.error(
      'This safety guard protects Render/Upstash free-tier quotas. Test locally first:',
    )
    console.error('  node scripts/test-rate-limit.js http://localhost:8000')
    process.exit(1)
  }

  const limits = {
    public: parsePositiveInt(process.env.RL_PUBLIC_PER_MIN, DEFAULT_LIMITS.public),
    auth: parsePositiveInt(process.env.RL_AUTH_PER_MIN, DEFAULT_LIMITS.auth),
    webhook: parsePositiveInt(process.env.RL_WEBHOOK_PER_MIN, DEFAULT_LIMITS.webhook),
    global: parsePositiveInt(process.env.RL_GLOBAL_PER_MIN, DEFAULT_LIMITS.global),
    expensive: parsePositiveInt(process.env.RL_EXPENSIVE_PER_MIN, DEFAULT_LIMITS.expensive),
  }

  const authToken = (process.env.TEST_AUTH_TOKEN || '').trim()
  const webhookSecret = (process.env.WEBHOOK_SECRET || '').trim()

  console.log(`Target: ${baseUrl}`)
  console.log(
    `Auth token: ${authToken ? 'provided (redacted)' : 'not set'} | Webhook secret: ${
      webhookSecret ? 'provided (redacted)' : 'not set'
    }`,
  )
  console.log(
    `Mode: assert=${args.assertMode} | includeExpensive=${args.includeExpensive} | allowProd=${args.allowProd}`,
  )
  if (isProd) {
    console.warn(
      'WARNING: Targeting a production host (--allow-prod). AUTH and burst checks count against live quotas and may return 429/503.',
    )
  }

  const results = []
  let assertionFailures = 0

  // 1. PUBLIC — GET /api/status (in-process per-worker across 2 Gunicorn workers)
  const publicBurstCount = limits.public + 10
  const publicConcurrency = 10
  console.log(
    `\n[1/4] PUBLIC burst: GET /api/status (${publicBurstCount} reqs, concurrency=${publicConcurrency})...`,
  )
  const publicRes = await runBurst({
    tier: 'PUBLIC',
    endpoint: 'GET /api/status',
    count: publicBurstCount,
    concurrency: publicConcurrency,
    limit: limits.public,
    makeRequest: () => ({
      url: `${baseUrl}/api/status`,
      method: 'GET',
      headers: { Accept: 'application/json' },
    }),
    expect429: true,
  })
  results.push(publicRes)
  if (!publicRes.passed) assertionFailures += 1

  // 2. AUTH — POST /api/auth/session/ with harmless empty payload (burst RL_AUTH_PER_MIN + 3)
  if (isProd) {
    console.warn(
      'WARNING: Running AUTH burst against production /api/auth/session/ with empty JSON {}.',
    )
  }
  console.log(`[2/4] AUTH burst: POST /api/auth/session/ (${limits.auth + 3} reqs)...`)
  const authRes = await runBurst({
    tier: 'AUTH',
    endpoint: 'POST /api/auth/session/',
    count: limits.auth + 3,
    limit: limits.auth,
    makeRequest: () => ({
      url: `${baseUrl}/api/auth/session/`,
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json',
      },
      body: JSON.stringify({}),
    }),
    expect429: true,
  })
  results.push(authRes)
  if (!authRes.passed) assertionFailures += 1

  // 3. WEBHOOK — Unsigned probe (expect 401; signed expects 202), then burst
  console.log('[3/4] WEBHOOK unsigned probe: POST /api/github/webhook/...')
  const unsignedProbe = await sendRequest({
    url: `${baseUrl}/api/github/webhook/`,
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Accept: 'application/json',
      'X-GitHub-Event': 'ping',
      'X-GitHub-Delivery': crypto.randomUUID(),
    },
    body: JSON.stringify({ zen: 'unsigned-probe' }),
  })
  const probeEval = evaluateWebhookProbe({ status: unsignedProbe.status, signed: false })
  results.push({
    tier: 'WEBHOOK:probe',
    endpoint: 'POST /api/github/webhook/',
    sent: 1,
    first429: null,
    counts: { [String(unsignedProbe.status)]: 1 },
    sampleHeaders: unsignedProbe.headers,
    expect429: false,
    passed: probeEval.passed,
    note: probeEval.note,
    detail: probeEval.detail,
  })
  if (!probeEval.passed) {
    console.warn(`  Note: ${probeEval.detail}`)
    assertionFailures += 1
  }

  const webhookBurstCount = limits.webhook + WEBHOOK_TOLERANCE
  if (webhookSecret) {
    console.log(
      `      WEBHOOK signed burst: POST /api/github/webhook/ (${webhookBurstCount} reqs)...`,
    )
    const webhookRes = await runBurst({
      tier: 'WEBHOOK:signed',
      endpoint: 'POST /api/github/webhook/',
      count: webhookBurstCount,
      limit: limits.webhook,
      signed: true,
      makeRequest: (i) => {
        const rawBody = JSON.stringify({ zen: `rate-limit-check-${i}` })
        return {
          url: `${baseUrl}/api/github/webhook/`,
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            Accept: 'application/json',
            'X-GitHub-Event': 'ping',
            'X-GitHub-Delivery': crypto.randomUUID(),
            'X-Hub-Signature-256': signWebhookPayload(rawBody, webhookSecret),
          },
          body: rawBody,
        }
      },
      expect429: true,
    })
    results.push(webhookRes)
    if (!webhookRes.passed) assertionFailures += 1
  } else {
    console.log(
      `      WEBHOOK unsigned burst (${webhookBurstCount} reqs; WEBHOOK_SECRET not set, expecting 429 near #${limits.webhook})...`,
    )
    const webhookRes = await runBurst({
      tier: 'WEBHOOK:burst',
      endpoint: 'POST /api/github/webhook/',
      count: webhookBurstCount,
      limit: limits.webhook,
      signed: false,
      makeRequest: (i) => ({
        url: `${baseUrl}/api/github/webhook/`,
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'application/json',
          'X-GitHub-Event': 'ping',
          'X-GitHub-Delivery': crypto.randomUUID(),
        },
        body: JSON.stringify({ zen: `unsigned-burst-${i}` }),
      }),
      expect429: true,
    })
    results.push(webhookRes)
    if (!webhookRes.passed) assertionFailures += 1
  }

  // 4. GLOBAL & EXPENSIVE
  if (authToken) {
    console.log(`[4/4] GLOBAL burst: GET /api/auth/me/ (${limits.global + 5} reqs)...`)
    const globalRes = await runBurst({
      tier: 'GLOBAL',
      endpoint: 'GET /api/auth/me/',
      count: limits.global + 5,
      limit: limits.global,
      makeRequest: () => ({
        url: `${baseUrl}/api/auth/me/`,
        method: 'GET',
        headers: {
          Accept: 'application/json',
          Authorization: `Bearer ${authToken}`,
        },
      }),
      expect429: true,
    })
    results.push(globalRes)
    if (!globalRes.passed) assertionFailures += 1

    if (args.includeExpensive) {
      console.log(
        `      EXPENSIVE burst: POST /api/pr-review/analyze/ (${limits.expensive + 3} reqs, empty payload)...`,
      )
      const expensiveRes = await runBurst({
        tier: 'EXPENSIVE',
        endpoint: 'POST /api/pr-review/analyze/',
        count: limits.expensive + 3,
        limit: limits.expensive,
        makeRequest: () => ({
          url: `${baseUrl}/api/pr-review/analyze/`,
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            Accept: 'application/json',
            Authorization: `Bearer ${authToken}`,
          },
          body: JSON.stringify({}),
        }),
        expect429: true,
      })
      results.push(expensiveRes)
      if (!expensiveRes.passed) assertionFailures += 1
    } else {
      console.log(
        '      EXPENSIVE burst skipped (pass --include-expensive to test POST /api/pr-review/analyze/).',
      )
      results.push({
        tier: 'EXPENSIVE',
        endpoint: 'POST /api/pr-review/analyze/',
        sent: 0,
        first429: null,
        counts: {},
        distOverride: '(skipped)',
        sampleHeaders: {},
        expect429: false,
        passed: true,
        note: 'SKIP',
        detail: null,
      })
    }
  } else {
    console.log(
      '[4/4] TEST_AUTH_TOKEN not set — skipping authenticated GLOBAL/EXPENSIVE bursts; confirming 401 without auth...',
    )
    const meProbe = await sendRequest({
      url: `${baseUrl}/api/auth/me/`,
      method: 'GET',
      headers: { Accept: 'application/json' },
    })
    const meEval = evaluateAuthProbe({ status: meProbe.status })
    results.push({
      tier: 'GLOBAL:unauth',
      endpoint: 'GET /api/auth/me/',
      sent: 1,
      first429: null,
      counts: { [String(meProbe.status)]: 1 },
      sampleHeaders: meProbe.headers,
      expect429: false,
      passed: meEval.passed,
      note: meEval.note,
      detail: meEval.detail,
    })
    if (!meEval.passed) assertionFailures += 1

    const expProbe = await sendRequest({
      url: `${baseUrl}/api/pr-review/analyze/`,
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json',
      },
      body: JSON.stringify({}),
    })
    const expEval = evaluateAuthProbe({ status: expProbe.status })
    results.push({
      tier: 'EXPENSIVE:unauth',
      endpoint: 'POST /api/pr-review/analyze/',
      sent: 1,
      first429: null,
      counts: { [String(expProbe.status)]: 1 },
      sampleHeaders: expProbe.headers,
      expect429: false,
      passed: expEval.passed,
      note: expEval.note,
      detail: expEval.detail,
    })
    if (!expEval.passed) assertionFailures += 1
  }

  printSummaryTable(results)

  if (assertionFailures > 0) {
    console.log(`Checks with failed assertions or unexpected status: ${assertionFailures}`)
    if (args.assertMode) {
      console.error('Exiting with code 1 (--assert enabled).')
      process.exit(1)
    }
  } else {
    console.log('All executed rate-limit checks succeeded.')
  }

  process.exit(0)
}

module.exports = {
  DEFAULT_LIMITS,
  WEBHOOK_TOLERANCE,
  parseArgs,
  parseHeaderInt,
  normalizeBaseUrl,
  isProtectedProdHost,
  formatDistribution,
  formatHeaders,
  isFailOpenSignature,
  evaluateWebhookProbe,
  evaluateAuthProbe,
  evaluateTierResult,
}

if (require.main === module) {
  main().catch((err) => {
    console.error(`Unexpected error: ${err?.message || err}`)
    process.exit(1)
  })
}
