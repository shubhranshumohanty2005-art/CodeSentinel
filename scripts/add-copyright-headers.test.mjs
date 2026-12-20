import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';
import headerTool from './add-copyright-headers.js';

const { hasCopyrightHeader, insertHeader, processDirectory } = headerTool;
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SCRIPT_PATH = path.join(__dirname, 'add-copyright-headers.js');

function mkTmpDir() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'cs-headers-'));
}

function writeFile(root, relPath, content) {
  const fullPath = path.join(root, relPath);
  fs.mkdirSync(path.dirname(fullPath), { recursive: true });
  fs.writeFileSync(fullPath, content, 'utf8');
  return fullPath;
}

test('insertHeader preserves shebang and Python encoding cookie', () => {
  const nodeSrc = '#!/usr/bin/env node\nconsole.log("hi");\n';
  const nodeOut = insertHeader(nodeSrc, '.js');
  assert.equal(nodeOut.changed, true);
  assert.ok(nodeOut.content.startsWith('#!/usr/bin/env node\n// Copyright (c) 2026 Shubhranshu Mohanty.'));

  const pySrc = '#!/usr/bin/env python3\n# -*- coding: utf-8 -*-\ndef hello():\n    return 1\n';
  const pyOut = insertHeader(pySrc, '.py');
  assert.equal(pyOut.changed, true);
  const lines = pyOut.content.split('\n');
  assert.equal(lines[0], '#!/usr/bin/env python3');
  assert.equal(lines[1], '# -*- coding: utf-8 -*-');
  assert.ok(lines[2].startsWith('# Copyright (c) 2026 Shubhranshu Mohanty.'));
});

test('insertHeader is idempotent and preserves CRLF line endings', () => {
  const crlfSrc = 'export const a = 1;\r\nexport const b = 2;\r\n';
  const first = insertHeader(crlfSrc, '.js');
  assert.equal(first.changed, true);
  assert.ok(first.content.includes('\r\n'));
  assert.ok(!first.content.replace(/\r\n/g, '').includes('\n'));
  assert.equal(hasCopyrightHeader(first.content), true);

  const second = insertHeader(first.content, '.js');
  assert.equal(second.changed, false);
  assert.equal(second.content, first.content);
});

test('processDirectory skips ignored directories, minified files, and non-target extensions', () => {
  const dir = mkTmpDir();
  try {
    const jsPath = writeFile(dir, 'src/app.js', 'export const x = 1;\n');
    const jsxPath = writeFile(dir, 'src/View.jsx', 'export default function View() { return null; }\n');
    const pyPath = writeFile(dir, 'backend/service.py', 'def run():\n    return True\n');

    const skipNm = writeFile(dir, 'node_modules/pkg/index.js', 'module.exports = {};\n');
    const skipDist = writeFile(dir, 'dist/bundle.js', 'console.log(1);\n');
    const skipGit = writeFile(dir, '.git/hooks/sample.py', 'pass\n');
    const skipMig = writeFile(dir, 'backend/migrations/0001_initial.py', 'pass\n');
    const skipVendor = writeFile(dir, 'frontend/vendor/lib.js', 'window.x = 1;\n');
    const skipMin = writeFile(dir, 'frontend/app.min.js', 'var a=1;\n');
    const skipMd = writeFile(dir, 'README.md', '# Docs\n');

    const checkBefore = processDirectory(dir, { apply: false });
    assert.equal(checkBefore.scanned, 3);
    assert.deepEqual(checkBefore.missing, ['backend/service.py', 'src/View.jsx', 'src/app.js']);

    const applyFirst = processDirectory(dir, { apply: true });
    assert.equal(applyFirst.updated.length, 3);

    const afterFirstContents = [jsPath, jsxPath, pyPath].map((p) => fs.readFileSync(p, 'utf8'));

    const applySecond = processDirectory(dir, { apply: true });
    assert.equal(applySecond.updated.length, 0);

    const afterSecondContents = [jsPath, jsxPath, pyPath].map((p) => fs.readFileSync(p, 'utf8'));
    assert.deepEqual(afterSecondContents, afterFirstContents);

    assert.equal(fs.readFileSync(skipNm, 'utf8'), 'module.exports = {};\n');
    assert.equal(fs.readFileSync(skipDist, 'utf8'), 'console.log(1);\n');
    assert.equal(fs.readFileSync(skipGit, 'utf8'), 'pass\n');
    assert.equal(fs.readFileSync(skipMig, 'utf8'), 'pass\n');
    assert.equal(fs.readFileSync(skipVendor, 'utf8'), 'window.x = 1;\n');
    assert.equal(fs.readFileSync(skipMin, 'utf8'), 'var a=1;\n');
    assert.equal(fs.readFileSync(skipMd, 'utf8'), '# Docs\n');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('CLI --check exits 1 when missing, --apply fixes, subsequent --check exits 0', () => {
  const dir = mkTmpDir();
  try {
    writeFile(dir, 'pkg/main.py', '#!/usr/bin/env python3\nprint("ok")\n');
    writeFile(dir, 'web/index.jsx', 'export const App = () => null;\n');

    const failRun = spawnSync(process.execPath, [SCRIPT_PATH, '--check', '--root', dir], {
      encoding: 'utf8',
    });
    assert.equal(failRun.status, 1);
    assert.ok(failRun.stderr.includes('pkg/main.py'));
    assert.ok(failRun.stderr.includes('web/index.jsx'));

    const applyRun = spawnSync(process.execPath, [SCRIPT_PATH, '--apply', '--root', dir], {
      encoding: 'utf8',
    });
    assert.equal(applyRun.status, 0);

    const passRun = spawnSync(process.execPath, [SCRIPT_PATH, '--check', '--root', dir], {
      encoding: 'utf8',
    });
    assert.equal(passRun.status, 0);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
