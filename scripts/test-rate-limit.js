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
  --assert              Exit non-zero if an expected 429 or security probe status fails
  --help, -h            Show this help text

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

const formatHeaders = (headers) => {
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

const runBurst = async ({ tier, endpoint, count, makeRequest, expect429 = true, concurrency = 1 }) => {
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

  const passed = expect429 ? first429 !== null : true
  let note = expect429 ? (first429 !== null ? 'PASS' : 'NO-429') : 'OK'
  if (lastError && Object.keys(counts).every((k) => k === 'ERR')) {
    note = `ERR(${lastError})`
  }

  return {
    tier,
    endpoint,
    sent: count,
    first429,
    counts,
    sampleHeaders: sample429Headers || lastHeaders,
    expect429,
    passed,
    note,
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
    { key: 'note', label: 'Result', width: 14 },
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
    public: parsePositiveInt(process.env.RL_PUBLIC_PER_MIN, 60),
    auth: parsePositiveInt(process.env.RL_AUTH_PER_MIN, 5),
    webhook: parsePositiveInt(process.env.RL_WEBHOOK_PER_MIN, 30),
    global: parsePositiveInt(process.env.RL_GLOBAL_PER_MIN, 100),
    expensive: parsePositiveInt(process.env.RL_EXPENSIVE_PER_MIN, 8),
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

  // 1. PUBLIC — GET /api/status (burst RL_PUBLIC_PER_MIN + 10 with bounded concurrency=10)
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

  // 3. WEBHOOK — Unsigned probe (expect 401 or 503), then burst (signed if WEBHOOK_SECRET set)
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
  const probeOk = unsignedProbe.status === 401 || unsignedProbe.status === 503
  results.push({
    tier: 'WEBHOOK:probe',
    endpoint: 'POST /api/github/webhook/',
    sent: 1,
    first429: null,
    counts: { [String(unsignedProbe.status)]: 1 },
    sampleHeaders: unsignedProbe.headers,
    expect429: false,
    passed: probeOk,
    note: probeOk ? 'PROBE-OK' : 'UNEXPECTED',
  })
  if (!probeOk) {
    console.warn(
      `  Note: Unsigned webhook probe returned ${unsignedProbe.status} (expected 401 or 503).`,
    )
    assertionFailures += 1
  }

  const webhookBurstCount = limits.webhook + 3
  if (webhookSecret) {
    console.log(
      `      WEBHOOK signed burst: POST /api/github/webhook/ (${webhookBurstCount} reqs)...`,
    )
    const webhookRes = await runBurst({
      tier: 'WEBHOOK:signed',
      endpoint: 'POST /api/github/webhook/',
      count: webhookBurstCount,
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
      `      WEBHOOK unsigned burst (${webhookBurstCount} reqs; WEBHOOK_SECRET not set, verifying 401/429/503)...`,
    )
    const webhookRes = await runBurst({
      tier: 'WEBHOOK:burst',
      endpoint: 'POST /api/github/webhook/',
      count: webhookBurstCount,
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
    // Without a secret, servers may reject with 401/503 before or alongside 429
    const onlyExpectedStatuses = Object.keys(webhookRes.counts).every((s) =>
      ['401', '429', '503'].includes(s),
    )
    webhookRes.passed = webhookRes.first429 !== null || onlyExpectedStatuses
    webhookRes.note =
      webhookRes.first429 !== null
        ? 'PASS'
        : onlyExpectedStatuses
          ? 'NO-429(AUTH)'
          : 'UNEXPECTED'
    results.push(webhookRes)
    if (webhookRes.first429 === null && !onlyExpectedStatuses) {
      assertionFailures += 1
    } else if (webhookRes.first429 === null && args.assertMode) {
      assertionFailures += 1
    }
  }

  // 4. GLOBAL & EXPENSIVE
  if (authToken) {
    console.log(`[4/4] GLOBAL burst: GET /api/auth/me/ (${limits.global + 5} reqs)...`)
    const globalRes = await runBurst({
      tier: 'GLOBAL',
      endpoint: 'GET /api/auth/me/',
      count: limits.global + 5,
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
    const meOk = meProbe.status === 401
    results.push({
      tier: 'GLOBAL:unauth',
      endpoint: 'GET /api/auth/me/',
      sent: 1,
      first429: null,
      counts: { [String(meProbe.status)]: 1 },
      sampleHeaders: meProbe.headers,
      expect429: false,
      passed: meOk,
      note: meOk ? '401-OK' : 'UNEXPECTED',
    })
    if (!meOk) assertionFailures += 1

    const expProbe = await sendRequest({
      url: `${baseUrl}/api/pr-review/analyze/`,
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json',
      },
      body: JSON.stringify({}),
    })
    const expOk = expProbe.status === 401
    results.push({
      tier: 'EXPENSIVE:unauth',
      endpoint: 'POST /api/pr-review/analyze/',
      sent: 1,
      first429: null,
      counts: { [String(expProbe.status)]: 1 },
      sampleHeaders: expProbe.headers,
      expect429: false,
      passed: expOk,
      note: expOk ? '401-OK' : 'UNEXPECTED',
    })
    if (!expOk) assertionFailures += 1
  }

  printSummaryTable(results)

  if (assertionFailures > 0) {
    console.log(`Checks with missing 429 or unexpected status: ${assertionFailures}`)
    if (args.assertMode) {
      console.error('Exiting with code 1 (--assert enabled).')
      process.exit(1)
    }
  } else {
    console.log('All executed rate-limit checks succeeded.')
  }

  process.exit(0)
}

main().catch((err) => {
  console.error(`Unexpected error: ${err?.message || err}`)
  process.exit(1)
})
