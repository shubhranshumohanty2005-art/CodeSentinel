import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { checkDist } from './check-dist.js';

const SCRIPT_PATH = path.resolve(path.dirname(fileURLToPath(import.meta.url)), 'check-dist.js');

function mkTmpDist() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'cs-check-dist-'));
}

function writeFile(root, relPath, content) {
  const full = path.join(root, relPath);
  fs.mkdirSync(path.dirname(full), { recursive: true });
  fs.writeFileSync(full, content);
}

test('passes on clean dist and reports file count, total size, and entry chunk', () => {
  const dir = mkTmpDist();
  try {
    writeFile(
      dir,
      'index.html',
      '<!doctype html><script type="module" src="/assets/index-abc123.js"></script>'
    );
    writeFile(dir, 'assets/index-abc123.js', 'console.log("hi");');
    writeFile(dir, 'assets/vendor-def456.js', 'export const v = 1;');

    const res = checkDist(dir);
    assert.equal(res.ok, true);
    assert.equal(res.violations.length, 0);
    assert.equal(res.fileCount, 3);
    assert.ok(res.totalBytes > 0);
    assert.equal(res.entryChunk?.path, 'assets/index-abc123.js');
    assert.equal(res.entryChunk?.bytes, Buffer.byteLength('console.log("hi");'));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('fails on .map file', () => {
  const dir = mkTmpDist();
  try {
    writeFile(dir, 'assets/index-abc123.js', 'export const a = 1;');
    writeFile(dir, 'assets/index-abc123.js.map', '{}');

    const res = checkDist(dir);
    assert.equal(res.ok, false);
    assert.ok(res.violations.some((v) => v.rule === 'sourcemap-file' && v.path.endsWith('.map')));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('fails on .env and .env.production files', () => {
  const dir = mkTmpDist();
  try {
    writeFile(dir, '.env', 'FOO=bar');
    writeFile(dir, 'nested/.env.production', 'BAZ=qux');

    const res = checkDist(dir);
    assert.equal(res.ok, false);
    const envViolations = res.violations.filter((v) => v.rule === 'env-file');
    assert.equal(envViolations.length, 2);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('fails on forbidden docs/, tests/, and .git/ directories', () => {
  const dir = mkTmpDist();
  try {
    writeFile(dir, 'docs/readme.md', '# hi');
    writeFile(dir, 'tests/unit.test.js', '');
    writeFile(dir, '.git/config', '');

    const res = checkDist(dir);
    assert.equal(res.ok, false);
    const dirViolations = res.violations.filter((v) => v.rule === 'forbidden-dir').map((v) => v.path);
    assert.deepEqual(dirViolations.sort(), ['.git/', 'docs/', 'tests/']);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('fails on un-stripped sourceMappingURL pragma in JS and CSS', () => {
  const dir = mkTmpDist();
  try {
    writeFile(dir, 'assets/app.js', 'const x=1;\n//# sourceMappingURL=app.js.map\n');
    writeFile(dir, 'assets/app.css', 'body{}\n/*# sourceMappingURL=app.css.map */\n');

    const res = checkDist(dir);
    assert.equal(res.ok, false);
    const pragmaViolations = res.violations.filter((v) => v.rule === 'sourcemap-pragma');
    assert.equal(pragmaViolations.length, 2);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('CLI exits 0 for clean dist and non-zero for violating or missing dist', () => {
  const cleanDir = mkTmpDist();
  const badDir = mkTmpDist();
  try {
    writeFile(cleanDir, 'index.html', '<script type="module" src="/assets/index-1.js"></script>');
    writeFile(cleanDir, 'assets/index-1.js', 'export default 1;');

    const okRun = spawnSync(process.execPath, [SCRIPT_PATH, '--dist', cleanDir], { encoding: 'utf8' });
    assert.equal(okRun.status, 0);
    assert.match(okRun.stdout, /Files:\s+2/);
    assert.match(okRun.stdout, /Entry chunk:\s+assets\/index-1\.js/);

    writeFile(badDir, 'assets/bad.js', '//# sourceMappingURL=bad.js.map');
    const badRun = spawnSync(process.execPath, [SCRIPT_PATH, '--dist', badDir], { encoding: 'utf8' });
    assert.notEqual(badRun.status, 0);
    assert.match(badRun.stderr, /sourcemap-pragma/);

    const missingRun = spawnSync(
      process.execPath,
      [SCRIPT_PATH, '--dist', path.join(badDir, 'does-not-exist')],
      { encoding: 'utf8' }
    );
    assert.notEqual(missingRun.status, 0);
  } finally {
    fs.rmSync(cleanDir, { recursive: true, force: true });
    fs.rmSync(badDir, { recursive: true, force: true });
  }
});
