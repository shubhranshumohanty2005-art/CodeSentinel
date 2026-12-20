#!/usr/bin/env node
// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

'use strict';

/**
 * Generates a fresh 32-byte hex GITHUB_WEBHOOK_SECRET (equivalent to `openssl rand -hex 32`)
 * and prints the exact Render + GitHub webhook settings. Does NOT write secrets to disk.
 */

const crypto = require('crypto');

const secret = crypto.randomBytes(32).toString('hex');

console.log('=== CodeSentinel GitHub Webhook Setup ===');
console.log('');
console.log('1. Generated Secret (equivalent to: openssl rand -hex 32)');
console.log(`   GITHUB_WEBHOOK_SECRET=${secret}`);
console.log('');
console.log('2. Set on Render:');
console.log('   Render Dashboard -> CodeSentinel-1 -> Environment -> Add Environment Variable');
console.log('   Key:   GITHUB_WEBHOOK_SECRET');
console.log('   Value: <paste the secret above>');
console.log('   Click Save Changes (triggers redeploy).');
console.log('');
console.log('3. Add on GitHub:');
console.log('   Repo -> Settings -> Webhooks -> Add webhook');
console.log('   Payload URL:  https://codesentinel-1-w52d.onrender.com/api/github/webhook/');
console.log('   Content type: application/json');
console.log('   Secret:       <paste the exact same secret above>');
console.log('   SSL verify:   Enable SSL verification');
console.log('   Events:       "Let me select individual events" -> check:');
console.log('                   - Pull requests');
console.log('                   - Pushes');
console.log('   Active:       checked');
console.log('');
console.log('4. Verify after Render finishes redeploying:');
console.log('   GITHUB_WEBHOOK_SECRET="<paste>" node scripts/test-webhook.js');
console.log('');
console.log('NOTE: Never commit this secret or paste it into issues/PRs.');
