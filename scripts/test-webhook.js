#!/usr/bin/env node
// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

'use strict';

/**
 * Verifies POST /api/github/webhook/ HMAC-SHA256 signature enforcement (Node 20+, zero deps).
 *
 * Usage:
 *   GITHUB_WEBHOOK_SECRET="<secret>" node scripts/test-webhook.js [baseUrl]
 *
 * Expects:
 *   - Correctly signed GitHub `ping` payload -> HTTP 202
 *   - Wrongly signed payload                 -> HTTP 401
 */

const crypto = require('crypto');

const DEFAULT_BASE_URL = 'https://codesentinel-1-w52d.onrender.com';

async function sendWebhook(url, body, signature, eventName, deliveryId) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 20000);
  try {
    return await fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-GitHub-Event': eventName,
        'X-GitHub-Delivery': deliveryId,
        'X-Hub-Signature-256': signature,
      },
      body,
      signal: controller.signal,
    });
  } finally {
    clearTimeout(timer);
  }
}

async function main() {
  const rawTarget = (process.argv[2] || process.env.BASE_URL || DEFAULT_BASE_URL).replace(/\/+$/, '');
  const secret = (process.env.GITHUB_WEBHOOK_SECRET || process.env.WEBHOOK_SECRET || '').trim();

  if (!secret) {
    console.error('ERROR: GITHUB_WEBHOOK_SECRET (or WEBHOOK_SECRET) env var is required.');
    console.error('Generate one with: node scripts/setup-webhook.js');
    process.exit(1);
  }

  const webhookUrl = rawTarget.endsWith('/api/github/webhook')
    ? `${rawTarget}/`
    : `${rawTarget}/api/github/webhook/`;
  const payload = JSON.stringify({ zen: 'Keep it logically awesome.', hook_id: 1 });
  const validSig = 'sha256=' + crypto.createHmac('sha256', secret).update(payload, 'utf8').digest('hex');
  const invalidSig = 'sha256=' + '0'.repeat(64);
  const deliveryPrefix = `verify-${Date.now()}`;

  console.log(`Target: ${webhookUrl}`);
  console.log('Secret: provided (redacted)\n');

  const validRes = await sendWebhook(webhookUrl, payload, validSig, 'ping', `${deliveryPrefix}-ok`);
  const validBody = await validRes.text().catch(() => '');
  const validOk = validRes.status === 202;

  const invalidRes = await sendWebhook(webhookUrl, payload, invalidSig, 'ping', `${deliveryPrefix}-bad`);
  const invalidBody = await invalidRes.text().catch(() => '');
  const invalidOk = invalidRes.status === 401;

  console.log(`Valid signature ping  -> HTTP ${validRes.status} (expected 202) [${validOk ? 'PASS' : 'FAIL'}] ${validBody}`);
  console.log(`Wrong signature probe -> HTTP ${invalidRes.status} (expected 401) [${invalidOk ? 'PASS' : 'FAIL'}] ${invalidBody}`);

  if (!validOk || !invalidOk) {
    if (validRes.status === 503) {
      console.error('\nHint: 503 means GITHUB_WEBHOOK_SECRET is not configured yet on the target server.');
    }
    process.exit(1);
  }
  console.log('\nWebhook signature verification passed.');
}

main().catch((err) => {
  console.error('Webhook test crashed:', err.message);
  process.exit(1);
});
