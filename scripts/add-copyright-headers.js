#!/usr/bin/env node
// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

'use strict';

/**
 * Idempotent copyright header checker/applier for CodeSentinel source files.
 *
 * Usage:
 *   node scripts/add-copyright-headers.js --check [--root <dir>]
 *   node scripts/add-copyright-headers.js --apply [--root <dir>]
 *
 * Targets: .py, .js, .jsx files.
 * Skips: node_modules, dist, build, .git, migrations, __pycache__, .venv, venv,
 *        vendor, vendored, third_party, htmlcov, coverage, .vite, *.min.js.
 * Preserves line 1 shebangs (#!) and PEP 263 Python encoding comments.
 */

const fs = require('node:fs');
const path = require('node:path');

const TARGET_EXTENSIONS = new Set(['.py', '.js', '.jsx']);

const SKIP_DIRS = new Set([
  '.git',
  'node_modules',
  'dist',
  'build',
  'migrations',
  '__pycache__',
  '.venv',
  'venv',
  'env',
  'vendor',
  'vendored',
  'third_party',
  'htmlcov',
  'coverage',
  '.vite',
  '.vercel',
  '.turbo',
  '.cache',
  'playwright-report',
  'test-results',
]);

const PY_HEADER_LINES = [
  '# Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.',
  '# Proprietary and confidential. See LICENSE and TERMS.md.',
];

const JS_HEADER_LINES = [
  '// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.',
  '// Proprietary and confidential. See LICENSE and TERMS.md.',
];

const ENCODING_RE = /^#.*coding[:=]\s*([-\w.]+)/;

function detectEol(content) {
  return content.includes('\r\n') ? '\r\n' : '\n';
}

function getHeaderLines(ext) {
  return ext === '.py' ? PY_HEADER_LINES : JS_HEADER_LINES;
}

function hasCopyrightHeader(content) {
  const head = content.split(/\r?\n/, 12).join('\n');
  return (
    /copyright\s*\(c\)\s*\d{4}\s+shubhranshu\s+mohanty/i.test(head) ||
    (/all\s+rights\s+reserved/i.test(head) && /codesentinel|shubhranshu\s+mohanty/i.test(head))
  );
}

function insertHeader(content, ext) {
  if (hasCopyrightHeader(content)) {
    return { content, changed: false };
  }

  const eol = detectEol(content);
  const headerLines = getHeaderLines(ext);
  const lines = content.split(/\r?\n/);

  let insertIndex = 0;
  if (lines[0] && lines[0].startsWith('#!')) {
    insertIndex = 1;
  }
  if (ext === '.py' && lines[insertIndex] && ENCODING_RE.test(lines[insertIndex])) {
    insertIndex += 1;
  }

  const prefix = lines.slice(0, insertIndex);
  const rest = lines.slice(insertIndex);

  const needsBlankAfter = rest.length > 0 && rest[0].trim() !== '';
  const merged = [
    ...prefix,
    ...headerLines,
    ...(needsBlankAfter ? [''] : []),
    ...rest,
  ];

  return { content: merged.join(eol), changed: true };
}

function shouldSkipDir(dirName) {
  return SKIP_DIRS.has(dirName);
}

function isTargetFile(filePath) {
  const base = path.basename(filePath);
  if (base.endsWith('.min.js')) {
    return false;
  }
  const ext = path.extname(base).toLowerCase();
  return TARGET_EXTENSIONS.has(ext);
}

function collectFiles(rootDir) {
  const results = [];

  function walk(currentDir) {
    const entries = fs.readdirSync(currentDir, { withFileTypes: true });
    for (const entry of entries) {
      if (entry.isDirectory()) {
        if (shouldSkipDir(entry.name)) {
          continue;
        }
        walk(path.join(currentDir, entry.name));
      } else if (entry.isFile()) {
        const fullPath = path.join(currentDir, entry.name);
        if (isTargetFile(fullPath)) {
          results.push(fullPath);
        }
      }
    }
  }

  walk(rootDir);
  results.sort();
  return results;
}

function processDirectory(rootDir, { apply = false } = {}) {
  const files = collectFiles(rootDir);
  const missing = [];
  const updated = [];

  for (const filePath of files) {
    const ext = path.extname(filePath).toLowerCase();
    const original = fs.readFileSync(filePath, 'utf8');
    if (hasCopyrightHeader(original)) {
      continue;
    }

    const rel = path.relative(rootDir, filePath).replace(/\\/g, '/');
    missing.push(rel);

    if (apply) {
      const { content, changed } = insertHeader(original, ext);
      if (changed) {
        fs.writeFileSync(filePath, content, 'utf8');
        updated.push(rel);
      }
    }
  }

  return { scanned: files.length, missing, updated };
}

function parseArgs(argv) {
  let mode = null;
  let rootDir = process.cwd();

  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--check') {
      mode = 'check';
    } else if (arg === '--apply') {
      mode = 'apply';
    } else if (arg === '--root' && argv[i + 1]) {
      rootDir = path.resolve(argv[i + 1]);
      i += 1;
    } else if (arg === '--help' || arg === '-h') {
      return { mode: 'help', rootDir };
    } else {
      throw new Error(`Unknown argument: ${arg}`);
    }
  }

  if (!mode) {
    mode = 'check';
  }
  return { mode, rootDir };
}

function main() {
  const { mode, rootDir } = parseArgs(process.argv.slice(2));
  if (mode === 'help') {
    console.log('Usage: node scripts/add-copyright-headers.js [--check | --apply] [--root <dir>]');
    return 0;
  }

  const apply = mode === 'apply';
  const result = processDirectory(rootDir, { apply });

  if (apply) {
    console.log(
      `Copyright headers applied: ${result.updated.length} updated out of ${result.scanned} scanned.`,
    );
    return 0;
  }

  if (result.missing.length > 0) {
    console.error(`Missing copyright headers (${result.missing.length}/${result.scanned}):`);
    for (const rel of result.missing) {
      console.error(`  - ${rel}`);
    }
    return 1;
  }

  console.log(`All ${result.scanned} source files have copyright headers.`);
  return 0;
}

if (require.main === module) {
  try {
    process.exitCode = main();
  } catch (err) {
    console.error(`Error: ${err.message}`);
    process.exitCode = 1;
  }
}

module.exports = {
  SKIP_DIRS,
  TARGET_EXTENSIONS,
  collectFiles,
  hasCopyrightHeader,
  insertHeader,
  parseArgs,
  processDirectory,
};
