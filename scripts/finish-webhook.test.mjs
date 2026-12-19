import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import finishWebhook from './finish-webhook.js';

const { parseDotEnv, upsertEnvKey, removeEnvKey, redact, runFinishWebhook } = finishWebhook;

const fakeToken = (tag) => `mock-${tag}-${crypto.randomBytes(8).toString('hex')}`;

function mkTmpDir() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'cs-finish-webhook-'));
}

function jsonResp(status, data) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async text() {
      return typeof data === 'string' ? data : JSON.stringify(data);
    },
  };
}

test('parseDotEnv, upsertEnvKey, removeEnvKey preserve unrelated entries', () => {
  const dir = mkTmpDir();
  try {
    const envPath = path.join(dir, '.env.ops');
    const mockKey = fakeToken('ops');
    const mockHook = fakeToken('hook');
    fs.writeFileSync(envPath, `# ops\nRENDER_API_KEY="${mockKey}"\nOTHER=keep\n`);
    const parsed = parseDotEnv(fs.readFileSync(envPath, 'utf8'));
    assert.equal(parsed.RENDER_API_KEY, mockKey);
    assert.equal(parsed.OTHER, 'keep');

    upsertEnvKey(envPath, 'GITHUB_WEBHOOK_SECRET', mockHook);
    const afterUpsert = parseDotEnv(fs.readFileSync(envPath, 'utf8'));
    assert.equal(afterUpsert.GITHUB_WEBHOOK_SECRET, mockHook);
    assert.equal(afterUpsert.RENDER_API_KEY, mockKey);

    const removed = removeEnvKey(envPath, 'RENDER_API_KEY');
    assert.equal(removed, true);
    const afterRemove = parseDotEnv(fs.readFileSync(envPath, 'utf8'));
    assert.equal(afterRemove.RENDER_API_KEY, undefined);
    assert.equal(afterRemove.GITHUB_WEBHOOK_SECRET, mockHook);
    assert.equal(afterRemove.OTHER, 'keep');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('runFinishWebhook happy path creates hook, verifies, masks secrets, and cleans RENDER_API_KEY', async () => {
  const dir = mkTmpDir();
  try {
    const envPath = path.join(dir, '.env.ops');
    const renderKey = fakeToken('render');
    fs.writeFileSync(envPath, `RENDER_API_KEY=${renderKey}\n`);

    const calls = [];
    const logs = [];
    let deployPollCount = 0;

    const mockFetch = async (url, init = {}) => {
      calls.push({ kind: 'http', method: init.method || 'GET', url, body: init.body });
      if (url.includes('/services?name=CodeSentinel-1')) {
        return jsonResp(200, [{ service: { id: 'srv-abc123', name: 'CodeSentinel-1' } }]);
      }
      if (url.endsWith('/services/srv-abc123/env-vars/GITHUB_WEBHOOK_SECRET') && init.method === 'PUT') {
        const payload = JSON.parse(init.body);
        assert.match(payload.value, /^[a-f0-9]{64}$/);
        return jsonResp(200, { key: 'GITHUB_WEBHOOK_SECRET' });
      }
      if (url.endsWith('/services/srv-abc123/deploys') && init.method === 'POST') {
        return jsonResp(201, { id: 'dep-xyz789' });
      }
      if (url.endsWith('/services/srv-abc123/deploys/dep-xyz789')) {
        deployPollCount += 1;
        return jsonResp(200, { id: 'dep-xyz789', status: deployPollCount >= 2 ? 'live' : 'update_in_progress' });
      }
      if (url.endsWith('/api/health?deep=true')) {
        return jsonResp(200, { status: 'healthy' });
      }
      if (url.endsWith('/services/srv-abc123/env-vars') && (init.method || 'GET') === 'GET') {
        return jsonResp(200, [
          { envVar: { key: 'ALLOWED_ORIGIN' } },
          { envVar: { key: 'MAX_BODY_BYTES' } },
          { envVar: { key: 'THROTTLE_TRUSTED_PROXIES' } },
          { envVar: { key: 'RL_PUBLIC_PER_MIN' } },
          { envVar: { key: 'GITHUB_WEBHOOK_SECRET' } },
        ]);
      }
      throw new Error(`Unexpected fetch: ${init.method || 'GET'} ${url}`);
    };

    let createdHookSecret = null;
    const mockRunCommand = (cmd, args, opts = {}) => {
      calls.push({ kind: 'cmd', cmd, args, hasInput: Boolean(opts.input) });
      if (cmd === 'gh' && args[1] === 'repos/shubhranshumohanty2005-art/CodeSentinel/hooks') {
        return { status: 0, stdout: '[]', stderr: '' };
      }
      if (cmd === 'gh' && args[1] === '-X' && args[2] === 'POST' && args[3].endsWith('/hooks')) {
        const body = JSON.parse(opts.input);
        createdHookSecret = body.config.secret;
        assert.deepEqual(body.events, ['pull_request', 'push']);
        assert.equal(body.config.content_type, 'json');
        // Secret must never appear in CLI args
        assert.equal(args.join(' ').includes(createdHookSecret), false);
        return { status: 0, stdout: JSON.stringify({ id: 4242 }), stderr: '' };
      }
      if (cmd === 'node' && args[0].endsWith('test-webhook.js')) {
        assert.equal(opts.env.GITHUB_WEBHOOK_SECRET, createdHookSecret);
        return { status: 0, stdout: 'ok', stderr: '' };
      }
      if (cmd === 'gh' && args[3] === 'repos/shubhranshumohanty2005-art/CodeSentinel/hooks/4242/pings') {
        return { status: 0, stdout: '', stderr: '' };
      }
      if (cmd === 'gh' && args[1].includes('/hooks/4242/deliveries')) {
        return { status: 0, stdout: JSON.stringify([{ status_code: 202 }]), stderr: '' };
      }
      if (cmd === 'node' && args[0].endsWith('test-rate-limit.js')) {
        assert.equal(opts.env.WEBHOOK_SECRET, createdHookSecret);
        assert.ok(args.includes('--allow-prod'));
        assert.ok(args.includes('--assert'));
        return { status: 0, stdout: 'ok', stderr: '' };
      }
      throw new Error(`Unexpected command: ${cmd} ${args.join(' ')}`);
    };

    const result = await runFinishWebhook({
      env: {},
      envOpsPath: envPath,
      fetchImpl: mockFetch,
      runCommand: mockRunCommand,
      sleepFn: async () => {},
      nodeBin: 'node',
      logger: (m) => logs.push(m),
      deployPollIntervalMs: 0,
      deliveryPollIntervalMs: 0,
    });

    assert.equal(result.serviceId, 'srv-abc123');
    assert.equal(result.hookId, 4242);
    assert.equal(result.hookAction, 'created');
    assert.equal(result.deliveryStatusCode, 202);
    assert.equal(result.removedRenderKey, true);
    assert.deepEqual(result.missingCoreKeys, []);

    // Never used bulk PUT /env-vars
    const bulkPut = calls.find(
      (c) => c.kind === 'http' && c.method === 'PUT' && c.url.endsWith('/env-vars')
    );
    assert.equal(bulkPut, undefined);

    // RENDER_API_KEY removed from .env.ops; GITHUB_WEBHOOK_SECRET retained
    const finalEnv = parseDotEnv(fs.readFileSync(envPath, 'utf8'));
    assert.equal(finalEnv.RENDER_API_KEY, undefined);
    assert.equal(finalEnv.GITHUB_WEBHOOK_SECRET, createdHookSecret);

    // Zero secret leakage in logs
    const joinedLogs = logs.join('\n');
    assert.equal(joinedLogs.includes(renderKey), false);
    assert.equal(joinedLogs.includes(createdHookSecret), false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('runFinishWebhook updates existing hook idempotently and reuses secret', async () => {
  const dir = mkTmpDir();
  try {
    const envPath = path.join(dir, '.env.ops');
    const existingSecret = crypto.randomBytes(32).toString('hex');
    fs.writeFileSync(envPath, `RENDER_API_KEY=${fakeToken('existing')}\nGITHUB_WEBHOOK_SECRET=${existingSecret}\n`);

    let patched = false;
    const mockFetch = async (url, init = {}) => {
      if (url.endsWith('/env-vars/GITHUB_WEBHOOK_SECRET')) return jsonResp(200, {});
      if (url.endsWith('/deploys')) return jsonResp(201, { id: 'dep-1' });
      if (url.endsWith('/deploys/dep-1')) return jsonResp(200, { status: 'live' });
      if (url.endsWith('/api/health?deep=true')) return jsonResp(200, { status: 'healthy' });
      if (url.endsWith('/env-vars')) return jsonResp(200, []);
      throw new Error(`Unexpected fetch: ${init.method || 'GET'} ${url}`);
    };
    const mockRunCommand = (cmd, args, opts = {}) => {
      if (cmd === 'gh' && args[1].endsWith('/hooks')) {
        return {
          status: 0,
          stdout: JSON.stringify([
            { id: 99, config: { url: 'https://codesentinel-1-w52d.onrender.com/api/github/webhook/' } },
          ]),
          stderr: '',
        };
      }
      if (cmd === 'gh' && args[2] === 'PATCH' && args[3].endsWith('/hooks/99')) {
        patched = true;
        assert.equal(JSON.parse(opts.input).config.secret, existingSecret);
        return { status: 0, stdout: '{}', stderr: '' };
      }
      if (cmd === 'gh' && args[3]?.endsWith('/hooks/99/pings')) return { status: 0, stdout: '', stderr: '' };
      if (cmd === 'gh' && args[1]?.includes('/deliveries')) {
        return { status: 0, stdout: JSON.stringify([{ status_code: 202 }]), stderr: '' };
      }
      return { status: 0, stdout: 'ok', stderr: '' };
    };

    const result = await runFinishWebhook({
      env: { RENDER_SERVICE_ID: 'srv-fixed' },
      envOpsPath: envPath,
      fetchImpl: mockFetch,
      runCommand: mockRunCommand,
      sleepFn: async () => {},
      logger: () => {},
    });
    assert.equal(patched, true);
    assert.equal(result.hookAction, 'updated');
    assert.equal(result.hookId, 99);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('runFinishWebhook fails cleanly without RENDER_API_KEY and redacts secrets on error', async () => {
  await assert.rejects(
    () => runFinishWebhook({ env: {}, envOpsPath: path.join(os.tmpdir(), 'does-not-exist-ops.env') }),
    /RENDER_API_KEY is required/
  );
  assert.equal(redact('boom secret12345 end', ['secret12345']), 'boom [REDACTED] end');

  const dir = mkTmpDir();
  try {
    const secretKey = fakeToken('fail');
    const envPath = path.join(dir, '.env.ops');
    fs.writeFileSync(envPath, `RENDER_API_KEY=${secretKey}\n`);
    await assert.rejects(
      () =>
        runFinishWebhook({
          env: { RENDER_SERVICE_ID: 'srv-1' },
          envOpsPath: envPath,
          fetchImpl: async (url) => {
            if (url.endsWith('/env-vars/GITHUB_WEBHOOK_SECRET')) return jsonResp(200, {});
            if (url.endsWith('/deploys')) return jsonResp(201, { id: 'dep-fail' });
            if (url.endsWith('/deploys/dep-fail')) return jsonResp(200, { status: 'build_failed' });
            throw new Error(`leak ${secretKey}`);
          },
          runCommand: () => ({ status: 0, stdout: '[]', stderr: '' }),
          sleepFn: async () => {},
          logger: () => {},
        }),
      /build_failed/
    );
    // RENDER_API_KEY kept on failure so the user can retry idempotently
    assert.equal(parseDotEnv(fs.readFileSync(envPath, 'utf8')).RENDER_API_KEY, secretKey);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
