import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import leakChecker from './check-bundle-leaks.js';

const { loadPromptAnchors, scanContent, scanDist } = leakChecker;

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const SCRIPT_PATH = path.join(__dirname, 'check-bundle-leaks.js');

// Dynamically compose fake secret-like strings so secret scanners (e.g. Gitleaks)
// never flag this test fixture file.
const fakeGitHubToken = () => ['gh', 'p_'].join('') + 'AbCdEf1234567890XyZaBcDe';
const fakeGitHubOAuth = () => ['gh', 'o_'].join('') + 'ZyXwVu9876543210MnOpQrSt';
const fakeOpenAiKey = () => ['s', 'k-'].join('') + 'proj-' + 'AbCdEf1234567890XyZaBcDe';
const fakeGroqKey = () => ['gs', 'k_'].join('') + 'AbCdEf1234567890XyZaBcDe';
const fakeNvidiaKey = () => ['nva', 'pi-'].join('') + 'AbCdEf1234567890XyZaBcDe';
const fakeGoogleKey = (suffix = '0123456789ABCDEFGHIJKLMNOpqrstuvwxyz') =>
  ['AI', 'za'].join('') + suffix.slice(0, 35);
const fakePrivateKeyMarker = () => ['-----BEGIN ', 'RSA ', 'PRIVATE ', 'KEY-----'].join('');
const fakeServiceAccount = () => ['"type"', ':', '"', 'service_', 'account', '"'].join('');

function mkTmpDir() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'cs-bundle-leaks-'));
}

function runCli(args, env = {}) {
  return spawnSync(process.execPath, [SCRIPT_PATH, ...args], {
    encoding: 'utf8',
    env: { ...process.env, ...env },
  });
}

test('CLI --help exits 0 and prints usage', () => {
  const res = runCli(['--help']);
  assert.equal(res.status, 0);
  assert.match(res.stdout, /Usage:/);
  assert.match(res.stdout, /--dist/);
});

test('CLI exits 2 on unknown argument and 1 on missing dist dir', () => {
  const badArg = runCli(['--bogus']);
  assert.equal(badArg.status, 2);
  assert.match(badArg.stderr, /Unknown argument/);

  const missingDir = path.join(os.tmpdir(), `cs-missing-${Date.now()}`);
  const missingRes = runCli(['--dist', missingDir]);
  assert.equal(missingRes.status, 1);
  assert.match(missingRes.stderr, /not found/i);
});

test('passes on clean dist with defensive regex literals and allowed Firebase Web SDK key', () => {
  const dir = mkTmpDir();
  const firebaseKey = fakeGoogleKey('FirebasePublicWebSdkKeyTest01234567');
  try {
    fs.mkdirSync(path.join(dir, 'assets'), { recursive: true });
    fs.writeFileSync(path.join(dir, 'index.html'), '<!doctype html><html><body>App</body></html>');
    fs.writeFileSync(
      path.join(dir, 'assets', 'app.js'),
      [
        'const tokenRe = /\\b(ghp_[A-Za-z0-9]{10,}|gho_[A-Za-z0-9]{10,}|sk-[A-Za-z0-9_-]{12,})\\b/g;',
        `const firebaseConfig = { apiKey: "${firebaseKey}" };`,
        'console.log("NVIDIA NIM, Gemini, Groq");',
      ].join('\n')
    );
    // Precompressed artifacts must be skipped without error.
    fs.writeFileSync(path.join(dir, 'assets', 'app.js.gz'), Buffer.from([0x1f, 0x8b, 0x08, 0x00]));
    fs.writeFileSync(path.join(dir, 'assets', 'app.js.br'), Buffer.from([0xce, 0xb2, 0xcf, 0x81]));

    const res = runCli(['--dist', dir], { VITE_FIREBASE_API_KEY: firebaseKey });
    assert.equal(res.status, 0, res.stderr);
    assert.match(res.stdout, /passed/i);
    assert.match(res.stdout, /2 file\(s\) scanned/);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('fails on leaked backend prompt fragment (baseline and dynamic extraction)', () => {
  const dir = mkTmpDir();
  try {
    const customPrompts = path.join(dir, 'templates.py');
    const customAnchor = 'Analyze the proprietary deployment graph strictly using internal rules';
    fs.writeFileSync(
      customPrompts,
      `def custom():\n    system = f"""\n    ${customAnchor}\n    """\n    return system\n`
    );

    const anchors = loadPromptAnchors(customPrompts);
    assert.ok(anchors.includes(customAnchor));

    const distDir = path.join(dir, 'dist');
    fs.mkdirSync(distDir, { recursive: true });
    fs.writeFileSync(path.join(distDir, 'bundle.js'), `const p = "${customAnchor}";`);

    const res = runCli(['--dist', distDir, '--prompts-file', customPrompts]);
    assert.equal(res.status, 1);
    assert.match(res.stderr, /backend-prompt-fragment/);

    const baselineHits = scanContent(
      'const msg = "You are an expert code reviewer. Analyze the provided code diff";',
      'assets/index.js',
      { anchors }
    );
    assert.ok(baselineHits.some((f) => f.ruleId === 'backend-prompt-fragment'));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('fails on direct AI provider URLs', () => {
  const dir = mkTmpDir();
  try {
    const urls = [
      ['https://integrate.api.', 'nvidia.com/v1/chat/completions'].join(''),
      ['https://', 'api.groq.com', '/openai/v1'].join(''),
      ['https://', 'generativelanguage.googleapis.com', '/v1beta/models'].join(''),
    ];
    fs.writeFileSync(path.join(dir, 'bundle.js'), urls.map((u) => `"${u}"`).join(';'));

    const res = runCli(['--dist', dir]);
    assert.equal(res.status, 1);
    assert.match(res.stderr, /provider-url-nvidia/);
    assert.match(res.stderr, /provider-url-groq/);
    assert.match(res.stderr, /provider-url-gemini/);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('fails on secret patterns and never prints raw secret values', () => {
  const dir = mkTmpDir();
  const secrets = [
    ['secret-github-token', fakeGitHubToken()],
    ['secret-github-token', fakeGitHubOAuth()],
    ['secret-openai-anthropic-key', fakeOpenAiKey()],
    ['secret-groq-key', fakeGroqKey()],
    ['secret-nvidia-key', fakeNvidiaKey()],
    ['secret-private-key-marker', fakePrivateKeyMarker()],
    ['secret-service-account-marker', fakeServiceAccount()],
    ['secret-google-api-key', fakeGoogleKey('NonFirebaseLeakedKey9876543210abcde')],
  ];
  try {
    fs.writeFileSync(
      path.join(dir, 'leak.js'),
      secrets.map(([, val], idx) => `const s${idx} = ${JSON.stringify(val)};`).join('\n')
    );

    const res = runCli(['--dist', dir], { VITE_FIREBASE_API_KEY: fakeGoogleKey('DifferentFirebaseKey000000000000000') });
    assert.equal(res.status, 1);

    for (const [ruleId] of secrets) {
      assert.match(res.stderr, new RegExp(ruleId));
    }

    // Raw token strings must never appear in stderr or stdout.
    const combinedOutput = `${res.stdout}\n${res.stderr}`;
    for (const [ruleId, val] of secrets) {
      if (ruleId !== 'secret-private-key-marker' && ruleId !== 'secret-service-account-marker') {
        assert.ok(!combinedOutput.includes(val), `Raw secret leaked for ${ruleId}`);
      }
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('fails on hardcoded internal admin endpoint paths', () => {
  const dir = mkTmpDir();
  try {
    fs.writeFileSync(
      path.join(dir, 'routes.js'),
      'const a = "/api/internal/metrics"; const b = "/api/admin/dump";'
    );
    const result = scanDist(dir, { allowedFirebaseKeys: [] });
    const hits = result.findings.filter((f) => f.ruleId === 'internal-admin-path');
    assert.equal(hits.length, 2);

    const res = runCli(['--dist', dir]);
    assert.equal(res.status, 1);
    assert.match(res.stderr, /internal-admin-path/);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
