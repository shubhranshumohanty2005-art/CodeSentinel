#!/usr/bin/env node
// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

/**
 * Build artifact integrity checker for CodeSentinel frontend dist/.
 *
 * Usage:
 *   node scripts/check-dist.js
 *   node scripts/check-dist.js --dist frontend/dist
 *
 * Fails non-zero if any forbidden file or inline sourceMappingURL pragma is found:
 *   - Any *.map file
 *   - Any .env or .env.* file
 *   - Any docs/, tests/, or .git/ directory segment
 *   - Any //# sourceMappingURL= or /*# sourceMappingURL= pragma in JS/CSS files
 */
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const FORBIDDEN_DIRS = new Set(['docs', 'tests', '.git']);
const TEXT_SCAN_EXTS = new Set(['.js', '.mjs', '.cjs', '.css']);
const SOURCE_MAP_PRAGMA_RE = /(?:\/\/|\/\*)[#@]\s*sourceMappingURL=/;

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(2)} kB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function isEnvFile(basename) {
  return basename === '.env' || basename.startsWith('.env.');
}

function walkFiles(rootDir, currentDir = rootDir, out = []) {
  const entries = fs.readdirSync(currentDir, { withFileTypes: true });
  for (const entry of entries) {
    const fullPath = path.join(currentDir, entry.name);
    const relPath = path.relative(rootDir, fullPath).split(path.sep).join('/');
    if (entry.isDirectory()) {
      if (FORBIDDEN_DIRS.has(entry.name)) {
        out.push({ kind: 'dir', name: entry.name, fullPath, relPath, size: 0 });
      }
      walkFiles(rootDir, fullPath, out);
    } else if (entry.isFile()) {
      const stat = fs.statSync(fullPath);
      out.push({ kind: 'file', name: entry.name, fullPath, relPath, size: stat.size });
    }
  }
  return out;
}

function findEntryChunk(distDir, files) {
  const indexHtmlPath = path.join(distDir, 'index.html');
  if (fs.existsSync(indexHtmlPath)) {
    const html = fs.readFileSync(indexHtmlPath, 'utf8');
    const match = html.match(/<script[^>]+type=["']module["'][^>]+src=["']\/?([^"'?#]+)["']/i);
    if (match) {
      const targetRel = match[1].replace(/^\.\//, '');
      const found = files.find((f) => f.kind === 'file' && f.relPath === targetRel);
      if (found) return found;
    }
  }
  return (
    files.find((f) => f.kind === 'file' && /^assets\/index-[^/]+\.js$/.test(f.relPath)) ||
    null
  );
}

export function checkDist(distDir) {
  const resolvedDir = path.resolve(distDir);
  if (!fs.existsSync(resolvedDir) || !fs.statSync(resolvedDir).isDirectory()) {
    return {
      ok: false,
      distDir: resolvedDir,
      error: `Dist directory does not exist: ${resolvedDir}`,
      violations: [],
      fileCount: 0,
      totalBytes: 0,
      entryChunk: null,
    };
  }

  const entries = walkFiles(resolvedDir);
  const files = entries.filter((e) => e.kind === 'file');
  const violations = [];
  let totalBytes = 0;

  for (const entry of entries) {
    if (entry.kind === 'dir') {
      violations.push({
        rule: 'forbidden-dir',
        path: `${entry.relPath}/`,
        message: `Forbidden directory "${entry.name}/" found in dist`,
      });
      continue;
    }

    totalBytes += entry.size;

    if (entry.name.endsWith('.map')) {
      violations.push({
        rule: 'sourcemap-file',
        path: entry.relPath,
        message: 'Source map file (.map) found in dist',
      });
    }

    if (isEnvFile(entry.name)) {
      violations.push({
        rule: 'env-file',
        path: entry.relPath,
        message: 'Environment file (.env*) found in dist',
      });
    }

    const ext = path.extname(entry.name).toLowerCase();
    if (TEXT_SCAN_EXTS.has(ext)) {
      const content = fs.readFileSync(entry.fullPath, 'utf8');
      if (SOURCE_MAP_PRAGMA_RE.test(content)) {
        violations.push({
          rule: 'sourcemap-pragma',
          path: entry.relPath,
          message: 'Un-stripped sourceMappingURL pragma found in asset',
        });
      }
    }
  }

  const entryChunk = findEntryChunk(resolvedDir, files);

  return {
    ok: violations.length === 0,
    distDir: resolvedDir,
    violations,
    fileCount: files.length,
    totalBytes,
    entryChunk: entryChunk ? { path: entryChunk.relPath, bytes: entryChunk.size } : null,
  };
}

function parseDistArg(argv) {
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--dist' && argv[i + 1]) {
      return argv[i + 1];
    }
    if (arg.startsWith('--dist=')) {
      return arg.slice('--dist='.length);
    }
  }

  // Default to frontend/dist when run from repo root, or dist/ when run from frontend/
  const cwdFrontendDist = path.resolve(process.cwd(), 'frontend', 'dist');
  const cwdDist = path.resolve(process.cwd(), 'dist');
  if (fs.existsSync(cwdFrontendDist)) return cwdFrontendDist;
  if (path.basename(process.cwd()) === 'frontend' || fs.existsSync(cwdDist)) return cwdDist;
  return cwdFrontendDist;
}

function main() {
  const distDir = parseDistArg(process.argv.slice(2));
  const result = checkDist(distDir);

  if (result.error) {
    console.error(`[check-dist] ERROR: ${result.error}`);
    process.exit(1);
  }

  const entrySummary = result.entryChunk
    ? `${result.entryChunk.path} (${formatBytes(result.entryChunk.bytes)})`
    : 'not found';

  console.log(`[check-dist] Scanned: ${result.distDir}`);
  console.log(`[check-dist] Files: ${result.fileCount}`);
  console.log(`[check-dist] Total size: ${formatBytes(result.totalBytes)} (${result.totalBytes} bytes)`);
  console.log(`[check-dist] Entry chunk: ${entrySummary}`);

  if (!result.ok) {
    console.error(`[check-dist] FAILED with ${result.violations.length} violation(s):`);
    for (const v of result.violations) {
      console.error(`  - [${v.rule}] ${v.path}: ${v.message}`);
    }
    process.exit(1);
  }

  console.log('[check-dist] OK — no forbidden files or sourceMappingURL pragmas found.');
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  main();
}
