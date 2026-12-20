#!/usr/bin/env node
// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

'use strict';

/**
 * Search GitHub Code Search API for registered canary markers in OTHER repos.
 *
 * Reads canary strings from the CANARY_STRINGS_JSON environment variable
 * (JSON array of strings). Skips cleanly with exit code 0 when unset or empty.
 * Never logs raw canary strings or tokens.
 *
 * Usage:
 *   CANARY_STRINGS_JSON='[...]' GITHUB_TOKEN=... node scripts/check-canaries.js [--report <path>]
 */

const fs = require('node:fs');
const path = require('node:path');

const DEFAULT_EXCLUDED_REPO = 'shubhranshumohanty2005-art/CodeSentinel';
const GITHUB_SEARCH_URL = 'https://api.github.com/search/code';

function parseArgs(argv) {
  let reportPath = null;
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--report' && argv[i + 1]) {
      reportPath = path.resolve(argv[i + 1]);
      i += 1;
    } else if (arg === '--help' || arg === '-h') {
      return { help: true, reportPath: null };
    } else {
      throw new Error(`Unknown argument: ${arg}`);
    }
  }
  return { help: false, reportPath };
}

function parseCanaryList(raw) {
  if (!raw || !raw.trim()) {
    return [];
  }
  const parsed = JSON.parse(raw);
  if (!Array.isArray(parsed)) {
    throw new Error('CANARY_STRINGS_JSON must be a JSON array of strings.');
  }
  return parsed
    .map((item) => (typeof item === 'string' ? item.trim() : ''))
    .filter((item) => item.length > 0);
}

function writeGithubOutput(key, value) {
  const outputPath = process.env.GITHUB_OUTPUT;
  if (!outputPath) {
    return;
  }
  fs.appendFileSync(outputPath, `${key}=${value}\n`, 'utf8');
}

function writeReport(reportPath, report) {
  if (!reportPath) {
    return;
  }
  fs.mkdirSync(path.dirname(reportPath), { recursive: true });
  fs.writeFileSync(reportPath, `${JSON.stringify(report, null, 2)}\n`, 'utf8');
}

const SLEEP_BETWEEN_SEARCHES_MS = 6500;

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function searchCode(query, token) {
  const url = `${GITHUB_SEARCH_URL}?q=${encodeURIComponent(query)}&per_page=20`;
  const headers = {
    Accept: 'application/vnd.github+json',
    'User-Agent': 'codesentinel-canary-scan',
    'X-GitHub-Api-Version': '2022-11-28',
  };
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }

  for (let attempt = 1; attempt <= 3; attempt += 1) {
    const response = await fetch(url, { headers });
    if (response.ok) {
      return response.json();
    }
    if ((response.status === 429 || response.status === 403) && attempt < 3) {
      const retryAfter = Number.parseInt(response.headers.get('retry-after') || '', 10);
      const waitMs = Number.isFinite(retryAfter) && retryAfter > 0
        ? Math.min(retryAfter * 1000, 65000)
        : 15000 * attempt;
      await sleep(waitMs);
      continue;
    }
    throw new Error(`GitHub Code Search API returned HTTP ${response.status}.`);
  }
  throw new Error('GitHub Code Search API exhausted retries.');
}

async function main() {
  const { help, reportPath } = parseArgs(process.argv.slice(2));
  if (help) {
    console.log('Usage: node scripts/check-canaries.js [--report <path>]');
    return 0;
  }

  const canaries = parseCanaryList(process.env.CANARY_STRINGS_JSON);
  if (canaries.length === 0) {
    console.log('CANARY_STRINGS_JSON is unset or empty — skipping canary scan cleanly.');
    const emptyReport = { skipped: true, found: false, totalMatches: 0, matches: [] };
    writeReport(reportPath, emptyReport);
    writeGithubOutput('has_matches', 'false');
    writeGithubOutput('skipped', 'true');
    return 0;
  }

  const token = process.env.CANARY_SEARCH_TOKEN || process.env.GITHUB_TOKEN || process.env.GH_TOKEN || '';
  if (!token) {
    console.log('GITHUB_TOKEN is unset — GitHub Code Search requires authentication; skipping cleanly.');
    const emptyReport = { skipped: true, found: false, totalMatches: 0, matches: [] };
    writeReport(reportPath, emptyReport);
    writeGithubOutput('has_matches', 'false');
    writeGithubOutput('skipped', 'true');
    return 0;
  }

  const excludedRepo = (process.env.GITHUB_REPOSITORY || DEFAULT_EXCLUDED_REPO).trim();
  const excludedLower = excludedRepo.toLowerCase();
  const matches = [];

  for (let idx = 0; idx < canaries.length; idx += 1) {
    if (idx > 0) {
      await sleep(SLEEP_BETWEEN_SEARCHES_MS);
    }
    const markerId = `canary-${String(idx + 1).padStart(2, '0')}`;
    const query = `"${canaries[idx]}" -repo:${excludedRepo}`;
    const payload = await searchCode(query, token);
    const items = Array.isArray(payload.items) ? payload.items : [];

    for (const item of items) {
      const repoFullName = item.repository && item.repository.full_name
        ? String(item.repository.full_name)
        : '';
      if (!repoFullName || repoFullName.toLowerCase() === excludedLower) {
        continue;
      }
      matches.push({
        markerId,
        repository: repoFullName,
        path: String(item.path || ''),
        htmlUrl: String(item.html_url || ''),
      });
    }
  }

  const report = {
    skipped: false,
    found: matches.length > 0,
    checkedCount: canaries.length,
    totalMatches: matches.length,
    matches,
  };

  writeReport(reportPath, report);
  writeGithubOutput('has_matches', report.found ? 'true' : 'false');
  writeGithubOutput('skipped', 'false');
  writeGithubOutput('match_count', String(report.totalMatches));

  if (report.found) {
    console.log(`Canary scan detected ${report.totalMatches} external match(es) across ${canaries.length} marker(s).`);
  } else {
    console.log(`Canary scan clean: 0 external matches across ${canaries.length} marker(s).`);
  }

  return 0;
}

if (require.main === module) {
  main()
    .then((code) => {
      process.exitCode = code;
    })
    .catch((err) => {
      console.error(`Canary scan failed: ${err.message}`);
      process.exitCode = 1;
    });
}

module.exports = {
  parseArgs,
  parseCanaryList,
};
