// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import path from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'
import rl from './test-rate-limit.js'

const {
  evaluateTierResult,
  evaluateWebhookProbe,
  evaluateAuthProbe,
  isFailOpenSignature,
  parseHeaderInt,
} = rl

const __filename = fileURLToPath(import.meta.url)
const __dirname = path.dirname(__filename)
const SCRIPT_PATH = path.join(__dirname, 'test-rate-limit.js')

test('CLI --help exits 0 and documents tier assertions', () => {
  const res = spawnSync(process.execPath, [SCRIPT_PATH, '--help'], { encoding: 'utf8' })
  assert.equal(res.status, 0)
  assert.match(res.stdout, /Usage:/)
  assert.match(res.stdout, /PUBLIC \/ GLOBAL/)
  assert.match(res.stdout, /FAIL-OPEN\(STORE\)/)
})

test('parseHeaderInt accepts 0 and rejects blank/negative values', () => {
  assert.equal(parseHeaderInt('0'), 0)
  assert.equal(parseHeaderInt('30'), 30)
  assert.equal(parseHeaderInt(''), null)
  assert.equal(parseHeaderInt(undefined), null)
  assert.equal(parseHeaderInt('-1'), null)
})

test('isFailOpenSignature detects Remaining equal to Limit', () => {
  assert.equal(
    isFailOpenSignature({ 'x-ratelimit-limit': '30', 'x-ratelimit-remaining': '30' }),
    true,
  )
  assert.equal(
    isFailOpenSignature({ 'x-ratelimit-limit': '30', 'x-ratelimit-remaining': '29' }),
    false,
  )
  assert.equal(
    isFailOpenSignature({ 'x-ratelimit-limit': '30', 'x-ratelimit-remaining': '0' }),
    false,
  )
  assert.equal(isFailOpenSignature({}), false)
})

test('PUBLIC passes for 2-worker in-process split (#44 with reported Limit=30)', () => {
  const res = evaluateTierResult(
    {
      tier: 'PUBLIC',
      sent: 70,
      first429: 44,
      counts: { 200: 53, 429: 17 },
      sampleHeaders: { 'x-ratelimit-limit': '30', 'x-ratelimit-remaining': '0' },
    },
    { limit: 60 },
  )
  assert.equal(res.passed, true)
  assert.equal(res.note, 'PASS')
})

test('PUBLIC passes within 2x default limit when worker reports Limit=60', () => {
  const res = evaluateTierResult(
    {
      tier: 'PUBLIC',
      sent: 70,
      first429: 58,
      counts: { 200: 60, 429: 10 },
      sampleHeaders: { 'x-ratelimit-limit': '60', 'x-ratelimit-remaining': '0' },
    },
    { limit: 60 },
  )
  assert.equal(res.passed, true)
  assert.equal(res.note, 'PASS')
})

test('PUBLIC fails when 429 exceeds 2x limit or is missing', () => {
  const late = evaluateTierResult(
    {
      tier: 'PUBLIC',
      sent: 140,
      first429: 125,
      counts: { 200: 124, 429: 16 },
      sampleHeaders: { 'x-ratelimit-limit': '60' },
    },
    { limit: 60 },
  )
  assert.equal(late.passed, false)
  assert.equal(late.note, '429-LATE')

  const missing = evaluateTierResult(
    {
      tier: 'PUBLIC',
      sent: 70,
      first429: null,
      counts: { 200: 70 },
      sampleHeaders: { 'x-ratelimit-limit': '30' },
    },
    { limit: 60 },
  )
  assert.equal(missing.passed, false)
  assert.equal(missing.note, 'NO-429')
})

test('AUTH passes when healthy first 429 lands at #6 (limit 5 + 1)', () => {
  const res = evaluateTierResult(
    {
      tier: 'AUTH',
      sent: 8,
      first429: 6,
      counts: { 400: 5, 429: 3 },
      sampleHeaders: { 'retry-after': '61', 'x-ratelimit-limit': '5', 'x-ratelimit-remaining': '0' },
    },
    { limit: 5 },
  )
  assert.equal(res.passed, true)
  assert.equal(res.note, 'PASS')
})

test('AUTH fails clearly with STORE-503 on fail-closed Redis outage (run 51265184625)', () => {
  const res = evaluateTierResult(
    {
      tier: 'AUTH',
      sent: 8,
      first429: null,
      counts: { 503: 8 },
      sampleHeaders: { 'retry-after': '5', 'x-ratelimit-limit': '5', 'x-ratelimit-remaining': '0' },
    },
    { limit: 5 },
  )
  assert.equal(res.passed, false)
  assert.equal(res.note, 'STORE-503')
  assert.match(res.detail, /fail-closed/)
})

test('AUTH distinguishes NO-429 from 503 and catches late 429', () => {
  const no429 = evaluateTierResult(
    {
      tier: 'AUTH',
      sent: 8,
      first429: null,
      counts: { 400: 8 },
      sampleHeaders: { 'x-ratelimit-limit': '5', 'x-ratelimit-remaining': '5' },
    },
    { limit: 5 },
  )
  assert.equal(no429.passed, false)
  assert.equal(no429.note, 'NO-429')

  const late = evaluateTierResult(
    {
      tier: 'AUTH',
      sent: 8,
      first429: 8,
      counts: { 400: 7, 429: 1 },
      sampleHeaders: { 'x-ratelimit-limit': '5', 'x-ratelimit-remaining': '0' },
    },
    { limit: 5 },
  )
  assert.equal(late.passed, false)
  assert.equal(late.note, '429-LATE')
})

test('WEBHOOK:probe expects 401 unsigned and 202 signed', () => {
  assert.deepEqual(evaluateWebhookProbe({ status: 401, signed: false }), {
    passed: true,
    note: 'PROBE-OK',
    detail: null,
  })
  assert.deepEqual(evaluateWebhookProbe({ status: 202, signed: true }), {
    passed: true,
    note: 'PROBE-OK',
    detail: null,
  })
  const unconfigured = evaluateWebhookProbe({ status: 503, signed: false })
  assert.equal(unconfigured.passed, false)
  assert.equal(unconfigured.note, 'UNCONFIGURED')
})

test('WEBHOOK:burst passes when 429 lands near #30 (#25-#35)', () => {
  const res = evaluateTierResult(
    {
      tier: 'WEBHOOK:burst',
      sent: 35,
      first429: 30,
      counts: { 401: 29, 429: 6 },
      sampleHeaders: { 'retry-after': '61', 'x-ratelimit-limit': '30', 'x-ratelimit-remaining': '0' },
    },
    { limit: 30, signed: false },
  )
  assert.equal(res.passed, true)
  assert.equal(res.note, 'PASS')

  const late = evaluateTierResult(
    {
      tier: 'WEBHOOK:burst',
      sent: 40,
      first429: 38,
      counts: { 401: 37, 429: 3 },
      sampleHeaders: { 'x-ratelimit-limit': '30', 'x-ratelimit-remaining': '0' },
    },
    { limit: 30, signed: false },
  )
  assert.equal(late.passed, false)
  assert.equal(late.note, '429-LATE')
})

test('WEBHOOK:burst flags 401:33 with Remaining=30 as FAIL-OPEN(STORE) (run 51265184625)', () => {
  const res = evaluateTierResult(
    {
      tier: 'WEBHOOK:burst',
      sent: 33,
      first429: null,
      counts: { 401: 33 },
      sampleHeaders: { 'x-ratelimit-limit': '30', 'x-ratelimit-remaining': '30' },
    },
    { limit: 30, signed: false },
  )
  assert.equal(res.passed, false)
  assert.equal(res.note, 'FAIL-OPEN(STORE)')
  assert.match(res.detail, /failed open/i)
})

test('GLOBAL:unauth and EXPENSIVE:unauth expect 401', () => {
  assert.equal(evaluateAuthProbe({ status: 401 }).passed, true)
  assert.equal(evaluateAuthProbe({ status: 401 }).note, '401-OK')
  assert.equal(evaluateAuthProbe({ status: 200 }).passed, false)
  assert.equal(evaluateAuthProbe({ status: 503 }).passed, false)
})
