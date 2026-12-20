#!/usr/bin/env node
// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

'use strict';

/**
 * CodeSentinel — End-to-end GitHub webhook & Render secret setup (Node 20+, zero deps).
 *
 * Usage:
 *   RENDER_API_KEY=<key> node scripts/finish-webhook.js [--dry-run] [--help]
 *
 * Reads credentials from process env first, falling back to gitignored `.env.ops`.
 * Never prints, logs, or passes secrets on the command line.
 *
 * What it does (idempotent):
 *   1. Looks up Render service ID for CodeSentinel-1 (unless RENDER_SERVICE_ID is set)
 *   2. Reuses GITHUB_WEBHOOK_SECRET (if present) or generates one via crypto.randomBytes(32)
 *   3. Sets GITHUB_WEBHOOK_SECRET via single-variable PUT /v1/services/{id}/env-vars/GITHUB_WEBHOOK_SECRET
 *      (NEVER calls the bulk env-vars PUT endpoint)
 *   4. Triggers a Render deploy and polls until status === "live"
 *   5. Confirms GET /api/health?deep=true returns HTTP 200 with "healthy"
 *   6. Lists Render env-var KEYS ONLY to verify core config keys still exist
 *   7. Creates or updates (PATCH) the GitHub webhook via `gh api` (secret passed on stdin)
 *   8. Runs scripts/test-webhook.js (expects 202 signed ping, 401 bad signature)
 *   9. Pings the GitHub hook and verifies the latest delivery returned 2xx
 *  10. Runs scripts/test-rate-limit.js --allow-prod --assert
 *  11. Removes RENDER_API_KEY from `.env.ops` (keeps GITHUB_WEBHOOK_SECRET in `.env.ops`)
 */

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const DEFAULTS = {
  renderApiBase: 'https://api.render.com/v1',
  serviceName: 'CodeSentinel-1',
  repo: 'shubhranshumohanty2005-art/CodeSentinel',
  apiBaseUrl: 'https://codesentinel-1-w52d.onrender.com',
  webhookUrl: 'https://codesentinel-1-w52d.onrender.com/api/github/webhook/',
  envOpsPath: path.resolve(process.cwd(), '.env.ops'),
  deployPollIntervalMs: 10000,
  deployTimeoutMs: 10 * 60 * 1000,
  deliveryPollAttempts: 6,
  deliveryPollIntervalMs: 3000,
};

const REQUIRED_ENV_KEYS_CHECK = ['ALLOWED_ORIGIN', 'MAX_BODY_BYTES', 'THROTTLE_TRUSTED_PROXIES'];
const FAILED_DEPLOY_STATES = new Set(['build_failed', 'update_failed', 'canceled', 'deactivated']);

function redact(text, secrets) {
  let out = String(text ?? '');
  for (const s of secrets) {
    if (s && s.length >= 6) {
      out = out.split(s).join('[REDACTED]');
    }
  }
  return out;
}

function parseDotEnv(content) {
  const result = {};
  for (const rawLine of String(content || '').split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith('#')) continue;
    const eq = line.indexOf('=');
    if (eq === -1) continue;
    const key = line.slice(0, eq).trim();
    let value = line.slice(eq + 1).trim();
    if (
      (value.startsWith('"') && value.endsWith('"')) ||
      (value.startsWith("'") && value.endsWith("'"))
    ) {
      value = value.slice(1, -1);
    }
    if (key) result[key] = value;
  }
  return result;
}

function upsertEnvKey(filePath, key, value) {
  const existing = fs.existsSync(filePath) ? fs.readFileSync(filePath, 'utf8') : '';
  const lines = existing ? existing.split(/\r?\n/) : [];
  let replaced = false;
  const updated = lines.map((line) => {
    const trimmed = line.trim();
    if (trimmed && !trimmed.startsWith('#')) {
      const eq = trimmed.indexOf('=');
      if (eq !== -1 && trimmed.slice(0, eq).trim() === key) {
        replaced = true;
        return `${key}=${value}`;
      }
    }
    return line;
  });
  if (!replaced) {
    if (updated.length > 0 && updated[updated.length - 1] !== '') {
      updated.push('');
    }
    updated.push(`${key}=${value}`);
  }
  fs.writeFileSync(filePath, updated.join('\n').replace(/\n+$/, '\n'), { mode: 0o600 });
}

function removeEnvKey(filePath, key) {
  if (!fs.existsSync(filePath)) return false;
  const existing = fs.readFileSync(filePath, 'utf8');
  const lines = existing.split(/\r?\n/);
  let removed = false;
  const kept = lines.filter((line) => {
    const trimmed = line.trim();
    if (trimmed && !trimmed.startsWith('#')) {
      const eq = trimmed.indexOf('=');
      if (eq !== -1 && trimmed.slice(0, eq).trim() === key) {
        removed = true;
        return false;
      }
    }
    return true;
  });
  if (removed) {
    const body = kept.join('\n').replace(/\n+$/, '');
    fs.writeFileSync(filePath, body ? `${body}\n` : '', { mode: 0o600 });
  }
  return removed;
}

function loadConfig(env = process.env, envOpsPath = DEFAULTS.envOpsPath) {
  const fileVars = fs.existsSync(envOpsPath)
    ? parseDotEnv(fs.readFileSync(envOpsPath, 'utf8'))
    : {};
  const get = (key, fallback = '') => (env[key] || fileVars[key] || fallback).trim();

  return {
    renderApiKey: get('RENDER_API_KEY'),
    renderServiceId: get('RENDER_SERVICE_ID'),
    serviceName: get('RENDER_SERVICE_NAME', DEFAULTS.serviceName),
    repo: get('GITHUB_REPO', DEFAULTS.repo),
    apiBaseUrl: get('API_BASE_URL', DEFAULTS.apiBaseUrl).replace(/\/+$/, ''),
    webhookUrl: get('WEBHOOK_URL', DEFAULTS.webhookUrl),
    webhookSecret: get('GITHUB_WEBHOOK_SECRET'),
    renderApiBase: get('RENDER_API_BASE', DEFAULTS.renderApiBase).replace(/\/+$/, ''),
    envOpsPath,
  };
}

function defaultRunCommand(cmd, args, opts = {}) {
  const res = spawnSync(cmd, args, {
    encoding: 'utf8',
    env: opts.env || process.env,
    input: opts.input,
    stdio: opts.capture === false ? ['pipe', 'inherit', 'inherit'] : ['pipe', 'pipe', 'pipe'],
  });
  if (res.error) {
    throw res.error;
  }
  return {
    status: res.status ?? 1,
    stdout: res.stdout || '',
    stderr: res.stderr || '',
  };
}

function defaultSleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function renderRequest(fetchImpl, config, method, apiPath, body) {
  const url = `${config.renderApiBase}${apiPath}`;
  const headers = {
    Authorization: `Bearer ${config.renderApiKey}`,
    Accept: 'application/json',
  };
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
  }
  const res = await fetchImpl(url, {
    method,
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const text = await res.text();
  let json = null;
  if (text) {
    try {
      json = JSON.parse(text);
    } catch {
      json = null;
    }
  }
  if (!res.ok) {
    throw new Error(`Render API ${method} ${apiPath} failed: HTTP ${res.status}`);
  }
  return json;
}

async function findRenderServiceId(fetchImpl, config) {
  if (config.renderServiceId) return config.renderServiceId;
  const query = encodeURIComponent(config.serviceName);
  const data = await renderRequest(fetchImpl, config, 'GET', `/services?name=${query}`);
  const items = Array.isArray(data) ? data : [];
  for (const item of items) {
    const svc = item.service || item;
    if (svc && svc.name === config.serviceName && typeof svc.id === 'string') {
      return svc.id;
    }
  }
  if (items.length === 1) {
    const svc = items[0].service || items[0];
    if (svc && typeof svc.id === 'string') return svc.id;
  }
  throw new Error(`Could not find Render service named "${config.serviceName}"`);
}

async function waitForDeployLive(fetchImpl, config, serviceId, deployId, sleepFn, timing) {
  const deadline = Date.now() + timing.deployTimeoutMs;
  let lastStatus = 'unknown';
  while (Date.now() <= deadline) {
    const data = await renderRequest(
      fetchImpl,
      config,
      'GET',
      `/services/${encodeURIComponent(serviceId)}/deploys/${encodeURIComponent(deployId)}`
    );
    const status = (data && (data.status || (data.deploy && data.deploy.status))) || 'unknown';
    lastStatus = status;
    if (status === 'live') return status;
    if (FAILED_DEPLOY_STATES.has(status)) {
      throw new Error(`Render deploy ${deployId} ended with status: ${status}`);
    }
    await sleepFn(timing.deployPollIntervalMs);
  }
  throw new Error(`Timed out waiting for Render deploy ${deployId} (last status: ${lastStatus})`);
}

async function runFinishWebhook(options = {}) {
  const env = options.env || process.env;
  const fetchImpl = options.fetchImpl || globalThis.fetch;
  const runCommand = options.runCommand || defaultRunCommand;
  const sleepFn = options.sleepFn || defaultSleep;
  const logger = options.logger || console.log;
  const dryRun = Boolean(options.dryRun);
  const envOpsPath = options.envOpsPath || DEFAULTS.envOpsPath;
  const timing = {
    deployPollIntervalMs: options.deployPollIntervalMs ?? DEFAULTS.deployPollIntervalMs,
    deployTimeoutMs: options.deployTimeoutMs ?? DEFAULTS.deployTimeoutMs,
    deliveryPollAttempts: options.deliveryPollAttempts ?? DEFAULTS.deliveryPollAttempts,
    deliveryPollIntervalMs: options.deliveryPollIntervalMs ?? DEFAULTS.deliveryPollIntervalMs,
  };
  const nodeBin = options.nodeBin || process.execPath;
  const repoRoot = options.repoRoot || path.resolve(__dirname, '..');

  const config = loadConfig(env, envOpsPath);
  const secretsToRedact = [];
  const log = (msg) => logger(redact(msg, secretsToRedact));

  if (!config.renderApiKey) {
    throw new Error(
      'RENDER_API_KEY is required (set in process env or gitignored .env.ops).'
    );
  }
  secretsToRedact.push(config.renderApiKey);

  const generatedSecret = !config.webhookSecret;
  const webhookSecret = config.webhookSecret || crypto.randomBytes(32).toString('hex');
  secretsToRedact.push(webhookSecret);

  try {
    if (dryRun) {
      log(`[DRY-RUN] Service name: ${config.serviceName}`);
      log(`[DRY-RUN] Repo: ${config.repo}`);
      log(`[DRY-RUN] Webhook URL: ${config.webhookUrl}`);
      log(`[DRY-RUN] Secret source: ${generatedSecret ? 'would generate 32-byte hex' : 'reuse existing'}`);
      log('[DRY-RUN] Would call single-variable PUT /v1/services/{id}/env-vars/GITHUB_WEBHOOK_SECRET');
      log('[DRY-RUN] Would trigger deploy, check /api/health?deep=true, sync GitHub hook, verify, and remove RENDER_API_KEY from .env.ops');
      return { dryRun: true };
    }

    if (generatedSecret && fs.existsSync(path.dirname(envOpsPath)) && !env.GITHUB_ACTIONS) {
      upsertEnvKey(envOpsPath, 'GITHUB_WEBHOOK_SECRET', webhookSecret);
      log('[1/9] Generated GITHUB_WEBHOOK_SECRET and saved to gitignored .env.ops (redacted).');
    } else {
      log(`[1/9] Using ${generatedSecret ? 'generated' : 'existing'} GITHUB_WEBHOOK_SECRET (redacted).`);
    }

    const serviceId = await findRenderServiceId(fetchImpl, config);
    log(`[2/9] Resolved Render service ID: ${serviceId}`);

    // Single-variable endpoint ONLY — never call bulk PUT /env-vars
    await renderRequest(
      fetchImpl,
      config,
      'PUT',
      `/services/${encodeURIComponent(serviceId)}/env-vars/GITHUB_WEBHOOK_SECRET`,
      { value: webhookSecret }
    );
    log('[3/9] Updated GITHUB_WEBHOOK_SECRET via single-variable Render endpoint.');

    const deployData = await renderRequest(
      fetchImpl,
      config,
      'POST',
      `/services/${encodeURIComponent(serviceId)}/deploys`,
      {}
    );
    const deployId = (deployData && (deployData.id || (deployData.deploy && deployData.deploy.id))) || '';
    if (!deployId) {
      throw new Error('Render deploy response missing deploy ID');
    }
    log(`[4/9] Triggered Render deploy ${deployId}; polling until live...`);
    await waitForDeployLive(fetchImpl, config, serviceId, deployId, sleepFn, timing);
    log(`[4/9] Render deploy ${deployId} is live.`);

    const healthRes = await fetchImpl(`${config.apiBaseUrl}/api/health?deep=true`, {
      headers: { Accept: 'application/json', 'Cache-Control': 'no-cache' },
    });
    const healthBody = await healthRes.text();
    if (healthRes.status !== 200 || !healthBody.includes('"healthy"')) {
      throw new Error(`Deep health check failed: HTTP ${healthRes.status}`);
    }
    log('[5/9] /api/health?deep=true returned HTTP 200 ("healthy").');

    // Keys-only check to confirm existing env vars were preserved
    const envVarList = await renderRequest(
      fetchImpl,
      config,
      'GET',
      `/services/${encodeURIComponent(serviceId)}/env-vars`
    );
    const presentKeys = (Array.isArray(envVarList) ? envVarList : [])
      .map((item) => (item.envVar ? item.envVar.key : item.key))
      .filter(Boolean);
    const missingRequired = REQUIRED_ENV_KEYS_CHECK.filter((k) => !presentKeys.includes(k));
    const rlKeys = presentKeys.filter((k) => k.startsWith('RL_'));
    log(
      `[5/9] Render env-var keys present (${presentKeys.length} total): RL_*=${rlKeys.length}, missing_core=[${missingRequired.join(',')}]`
    );

    // Create or update GitHub webhook (secret passed via stdin JSON — never argv)
    const hooksRes = runCommand('gh', ['api', `repos/${config.repo}/hooks`], { env });
    if (hooksRes.status !== 0) {
      throw new Error(`gh api list hooks failed (exit ${hooksRes.status}): ${redact(hooksRes.stderr, secretsToRedact)}`);
    }
    const existingHooks = JSON.parse(hooksRes.stdout || '[]');
    const matchedHook = existingHooks.find((h) => h && h.config && h.config.url === config.webhookUrl);
    const hookPayload = JSON.stringify({
      name: 'web',
      active: true,
      events: ['pull_request', 'push'],
      config: {
        url: config.webhookUrl,
        content_type: 'json',
        secret: webhookSecret,
        insecure_ssl: '0',
      },
    });

    let hookId;
    let hookAction;
    if (matchedHook && matchedHook.id) {
      hookAction = 'updated';
      hookId = matchedHook.id;
      const patchRes = runCommand(
        'gh',
        ['api', '-X', 'PATCH', `repos/${config.repo}/hooks/${hookId}`, '--input', '-'],
        { env, input: hookPayload }
      );
      if (patchRes.status !== 0) {
        throw new Error(`gh api PATCH hook ${hookId} failed (exit ${patchRes.status})`);
      }
    } else {
      hookAction = 'created';
      const createRes = runCommand(
        'gh',
        ['api', '-X', 'POST', `repos/${config.repo}/hooks`, '--input', '-'],
        { env, input: hookPayload }
      );
      if (createRes.status !== 0) {
        throw new Error(`gh api POST hook failed (exit ${createRes.status})`);
      }
      const created = JSON.parse(createRes.stdout || '{}');
      hookId = created.id;
      if (!hookId) throw new Error('GitHub hook creation response missing id');
    }
    log(`[6/9] GitHub webhook ${hookAction}: id=${hookId}`);

    // Run scripts/test-webhook.js (202 signed, 401 bad signature)
    const testWebhookPath = path.join(repoRoot, 'scripts', 'test-webhook.js');
    const twRes = runCommand(nodeBin, [testWebhookPath, config.apiBaseUrl], {
      env: { ...env, GITHUB_WEBHOOK_SECRET: webhookSecret, WEBHOOK_SECRET: webhookSecret },
    });
    if (twRes.status !== 0) {
      throw new Error(`scripts/test-webhook.js failed (exit ${twRes.status}): ${redact(twRes.stderr || twRes.stdout, secretsToRedact)}`);
    }
    log('[7/9] scripts/test-webhook.js passed (202 signed ping, 401 wrong signature).');

    // Trigger GitHub ping and verify latest delivery is 2xx
    const pingRes = runCommand('gh', ['api', '-X', 'POST', `repos/${config.repo}/hooks/${hookId}/pings`], { env });
    if (pingRes.status !== 0) {
      throw new Error(`gh api ping hook ${hookId} failed (exit ${pingRes.status})`);
    }
    let deliveryStatusCode = 0;
    for (let attempt = 1; attempt <= timing.deliveryPollAttempts; attempt++) {
      const delivRes = runCommand(
        'gh',
        ['api', `repos/${config.repo}/hooks/${hookId}/deliveries?per_page=5`],
        { env }
      );
      if (delivRes.status === 0) {
        const deliveries = JSON.parse(delivRes.stdout || '[]');
        if (deliveries.length > 0 && typeof deliveries[0].status_code === 'number') {
          deliveryStatusCode = deliveries[0].status_code;
          if (deliveryStatusCode >= 200 && deliveryStatusCode < 300) break;
        }
      }
      if (attempt < timing.deliveryPollAttempts) {
        await sleepFn(timing.deliveryPollIntervalMs);
      }
    }
    if (deliveryStatusCode < 200 || deliveryStatusCode >= 300) {
      throw new Error(`Latest GitHub webhook delivery did not return 2xx (got ${deliveryStatusCode})`);
    }
    log(`[8/9] GitHub webhook ping delivery succeeded (HTTP ${deliveryStatusCode}).`);

    // Run scripts/test-rate-limit.js --allow-prod --assert
    const rlScriptPath = path.join(repoRoot, 'scripts', 'test-rate-limit.js');
    const rlRes = runCommand(
      nodeBin,
      [rlScriptPath, config.apiBaseUrl, '--allow-prod', '--assert'],
      {
        env: { ...env, WEBHOOK_SECRET: webhookSecret, GITHUB_WEBHOOK_SECRET: webhookSecret },
      }
    );
    if (rlRes.status !== 0) {
      throw new Error(`scripts/test-rate-limit.js failed (exit ${rlRes.status})`);
    }
    log('[9/9] scripts/test-rate-limit.js --allow-prod --assert passed.');

    // Remove RENDER_API_KEY from .env.ops after full success (keep GITHUB_WEBHOOK_SECRET)
    const removedRenderKey = removeEnvKey(envOpsPath, 'RENDER_API_KEY');
    if (removedRenderKey) {
      log('[cleanup] Removed RENDER_API_KEY from .env.ops (kept GITHUB_WEBHOOK_SECRET).');
    }

    return {
      serviceId,
      deployId,
      hookId,
      hookAction,
      deliveryStatusCode,
      envVarCount: presentKeys.length,
      missingCoreKeys: missingRequired,
      removedRenderKey,
    };
  } catch (err) {
    throw new Error(redact(err && err.message ? err.message : String(err), secretsToRedact));
  }
}

function printHelp() {
  console.log(
    [
      'Usage: RENDER_API_KEY=<key> node scripts/finish-webhook.js [--dry-run] [--help]',
      '',
      'Reads RENDER_API_KEY (and optional GITHUB_WEBHOOK_SECRET / RENDER_SERVICE_ID)',
      'from process env or gitignored .env.ops. Never prints secrets.',
      '',
      'Optional env overrides:',
      '  RENDER_SERVICE_ID    Skip name lookup for CodeSentinel-1',
      '  RENDER_SERVICE_NAME  Default: CodeSentinel-1',
      '  GITHUB_REPO          Default: shubhranshumohanty2005-art/CodeSentinel',
      '  API_BASE_URL         Default: https://codesentinel-1-w52d.onrender.com',
      '  WEBHOOK_URL          Default: https://codesentinel-1-w52d.onrender.com/api/github/webhook/',
    ].join('\n')
  );
}

if (require.main === module) {
  const args = new Set(process.argv.slice(2));
  if (args.has('--help') || args.has('-h')) {
    printHelp();
    process.exit(0);
  }
  runFinishWebhook({ dryRun: args.has('--dry-run') })
    .then((result) => {
      if (!result.dryRun) {
        console.log(
          `\nDone. serviceId=${result.serviceId} deployId=${result.deployId} hookId=${result.hookId} (${result.hookAction}) delivery=${result.deliveryStatusCode}`
        );
      }
    })
    .catch((err) => {
      console.error(`ERROR: ${err.message}`);
      process.exit(1);
    });
}

module.exports = {
  parseDotEnv,
  upsertEnvKey,
  removeEnvKey,
  redact,
  runFinishWebhook,
};
