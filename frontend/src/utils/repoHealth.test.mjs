import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ReactMarkdown from 'react-markdown';
import {
  formatReviewedPRLabel,
  getFailedPRs,
  getFallbackNoticeText,
  getHealthCounts,
  isSummaryFallback,
} from './repoHealth.js';
import { safeMarkdownUrlTransform } from './markdownSafety.js';

test('getHealthCounts reads new report shape with succeeded, failed, total, and cached counts', () => {
  const report = {
    openPRCount: 3,
    totalOpenPRs: 7,
    failedPRCount: 2,
    cachedPRCount: 1,
    prReviews: [
      { number: 10, title: 'Add caching', summary: 'Looks good' },
      { number: 11, title: 'Fix typo', summary: 'Clean' },
      { number: 12, title: 'Refactor auth', summary: 'Check edge case' },
      { number: 13, title: 'Large migration', error: 'Diff fetch failed' },
      { number: 14, title: 'Broken patch', error: 'Timeout' },
    ],
  };

  assert.deepEqual(getHealthCounts(report), {
    reviewed: 3,
    total: 7,
    failed: 2,
    unreviewed: 2,
    cached: 1,
    issues: 0,
    prsTruncated: false,
    issuesTruncated: false,
    selectionNote: '',
  });
  assert.equal(getFailedPRs(report).length, 2);
});

test('getHealthCounts safely handles legacy report shape with only openPRCount', () => {
  const legacyReport = {
    openPRCount: 4,
    openIssueCount: 2,
    healthSummary: 'Legacy summary',
  };

  assert.deepEqual(getHealthCounts(legacyReport), {
    reviewed: 4,
    total: null,
    failed: 0,
    unreviewed: 0,
    cached: 0,
    issues: 2,
    prsTruncated: false,
    issuesTruncated: false,
    selectionNote: '',
  });
  assert.deepEqual(getFailedPRs(legacyReport), []);
});

test('getHealthCounts handles legacy prReviews with embedded errors and null input', () => {
  const legacyWithErrors = {
    openPRCount: 3,
    prReviews: [
      { number: 1, title: 'OK PR', summary: 'Fine' },
      { number: 2, title: 'OK PR 2', summary: 'Fine' },
      { number: 3, title: 'Failed PR', error: '502 Bad Gateway' },
    ],
  };

  assert.deepEqual(getHealthCounts(legacyWithErrors), {
    reviewed: 2,
    total: null,
    failed: 1,
    unreviewed: 0,
    cached: 0,
    issues: 0,
    prsTruncated: false,
    issuesTruncated: false,
    selectionNote: '',
  });
  assert.deepEqual(getHealthCounts(null), {
    reviewed: 0,
    total: null,
    failed: 0,
    unreviewed: 0,
    cached: 0,
    issues: 0,
    prsTruncated: false,
    issuesTruncated: false,
    selectionNote: '',
  });
});

test('formatReviewedPRLabel shows partial, truncated, exact, and zero PR labels', () => {
  assert.equal(formatReviewedPRLabel({ reviewed: 5, total: 17, prsTruncated: false }), '5 of 17 open PRs reviewed');
  assert.equal(formatReviewedPRLabel({ reviewed: 5, total: 1000, prsTruncated: true }), '5 of 1000+ open PRs reviewed');
  assert.equal(formatReviewedPRLabel({ reviewed: 5, total: 5, prsTruncated: false }), 'Open PRs Reviewed');
  assert.equal(formatReviewedPRLabel({ reviewed: 0, total: 0, prsTruncated: false }), '0 Open PRs');
});

test('getFailedPRs prefers explicit failedPRs array when present', () => {
  const report = {
    openPRCount: 1,
    failedPRCount: 1,
    failedPRs: [{ number: 42, title: 'Retry me', error: 'Rate limit exceeded' }],
    prReviews: [{ number: 1, title: 'Good PR', summary: 'OK' }],
  };

  assert.deepEqual(getFailedPRs(report), [
    { number: 42, title: 'Retry me', error: 'Rate limit exceeded' },
  ]);
});

test('isSummaryFallback identifies fallback flags and providers accurately', () => {
  assert.equal(isSummaryFallback({ summaryFallback: true, aiProvider: 'nvidia' }), true);
  assert.equal(isSummaryFallback({ aiProvider: 'fallback-rule' }), true);
  assert.equal(isSummaryFallback({ aiProvider: 'none' }), true);
  assert.equal(isSummaryFallback({ aiProvider: 'nvidia', summaryFallback: false }), false);
  assert.equal(isSummaryFallback({ aiProvider: 'nvidia' }), false);
  assert.equal(isSummaryFallback(null), false);
});

test('getFallbackNoticeText returns explicit summaryError or friendly default', () => {
  assert.equal(
    getFallbackNoticeText({ summaryError: 'Provider rate limit hit; retry shortly.' }),
    'Provider rate limit hit; retry shortly.'
  );
  const fallback = getFallbackNoticeText({ summaryError: '   ' });
  assert.match(fallback, /rule-based summary/i);
  assert.match(fallback, /retry/i);
  assert.equal(getFallbackNoticeText(null), fallback);
});

test('client.js passes summary_only only when opts.summaryOnly is truthy and preserves SSE streaming', () => {
  const clientSrc = fs.readFileSync(new URL('../api/client.js', import.meta.url), 'utf8');
  assert.match(clientSrc, /export function runHealthAgent\(repo,\s*opts\)/);
  assert.match(clientSrc, /opts\?\.summaryOnly\s*\?\s*\{\s*repo,\s*summary_only:\s*true\s*\}\s*:\s*\{\s*repo\s*\}/);
  assert.match(clientSrc, /withAiConsent\(body,\s*opts\)/);
  assert.match(clientSrc, /if \(opts\?\.onProgress\)\s*\{\s*return streamPost\('\/agents\/repo-health\/run\/'/);
});

test('Dashboard.jsx wires summaryOnly option safely without leaking SyntheticEvent', () => {
  const dashboardSrc = fs.readFileSync(new URL('../pages/Dashboard.jsx', import.meta.url), 'utf8');
  assert.match(dashboardSrc, /const handleRunHealth = async \(\{ summaryOnly = false \} = \{\}\) =>/);
  assert.match(dashboardSrc, /onClick=\{\(\) => handleRunHealth\(\)\}/);
  assert.match(dashboardSrc, /onClick=\{\(\) => handleRunHealth\(\{ summaryOnly: true \}\)\}/);
  assert.match(dashboardSrc, /summaryOnly,/);
  assert.match(dashboardSrc, /'Retrying summary\.\.\.'/);
  assert.match(dashboardSrc, /Retry summary/);
  assert.match(dashboardSrc, /from cache/);
  assert.match(dashboardSrc, /formatReviewedPRLabel\(healthCounts\)/);
  assert.match(dashboardSrc, /healthCounts\.selectionNote/);
  assert.match(dashboardSrc, /ReactMarkdown/);
  assert.match(dashboardSrc, /urlTransform=\{safeMarkdownUrlTransform\}/);
  assert.doesNotMatch(dashboardSrc, /rehype-raw|dangerouslySetInnerHTML/);
  assert.match(dashboardSrc, /isSummaryFallback\(healthReport\)/);
  assert.match(dashboardSrc, /getFallbackNoticeText\(healthReport\)/);
  assert.match(dashboardSrc, /getHealthCounts\(healthReport\)/);
  assert.doesNotMatch(dashboardSrc, /onClick=\{handleRunHealth\}/);
  assert.doesNotMatch(dashboardSrc, /onRetry=\{handleRunHealth\}/);
});

test('Dashboard.jsx calls batch estimate/run/status/cancel and resumes after refresh', () => {
  const dashboardSrc = fs.readFileSync(new URL('../pages/Dashboard.jsx', import.meta.url), 'utf8');
  const clientSrc = fs.readFileSync(new URL('../api/client.js', import.meta.url), 'utf8');
  // Client uses single-repo contract matching backend (no double /api prefix).
  assert.doesNotMatch(clientSrc, /\/api\/agents\/repo-health\//);
  assert.match(clientSrc, /export function runBatchHealth\(repo,\s*opts\s*=\s*\{\}\)/);
  assert.match(clientSrc, /const body = \{ repo \};/);
  assert.match(clientSrc, /body\.run_id = opts\.runId;/);
  assert.doesNotMatch(clientSrc, /repo_fulls/);
  // Real API calls wired.
  assert.match(dashboardSrc, /await getBatchEstimate\(/);
  assert.match(dashboardSrc, /await runBatchHealth\(/);
  assert.match(dashboardSrc, /await getBatchRunStatus\(/);
  assert.match(dashboardSrc, /cancelBatchRun\(/);
  // Start / Confirm / Continue / Cancel controls exist.
  assert.match(dashboardSrc, /handleRequestBatchEstimate/);
  assert.match(dashboardSrc, /handleConfirmStartBatch/);
  assert.match(dashboardSrc, /handleContinueBatch/);
  assert.match(dashboardSrc, /handleCancelBatch/);
  // Resume after a page refresh via persisted run id.
  assert.match(dashboardSrc, /BATCH_RUN_STORAGE_KEY/);
  assert.match(dashboardSrc, /localStorage\.getItem\(BATCH_RUN_STORAGE_KEY\)/);
  assert.match(dashboardSrc, /persistBatchRun\(/);
  assert.match(dashboardSrc, /clearPersistedBatchRun\(\)/);
  // Automatic 429 retry is strictly bounded and halted on Cancel.
  assert.match(dashboardSrc, /const MAX_AUTO_429_RETRIES = 3;/);
  assert.match(dashboardSrc, /nextAttempt > MAX_AUTO_429_RETRIES/);
  assert.match(dashboardSrc, /auto429AttemptsRef\.current >= MAX_AUTO_429_RETRIES/);
  assert.match(dashboardSrc, /cancelRequestedRef\.current = true;/);
});

test('local dev auth is gated behind a dev build and explicit flag', () => {
  const src = fs.readFileSync(new URL('../firebase.js', import.meta.url), 'utf8');
  // Requires BOTH a dev build (import.meta.env.DEV) and an explicit flag.
  assert.match(src, /import\.meta\.env\.DEV && import\.meta\.env\.VITE_LOCAL_DEV_AUTH === 'true'/);
  assert.match(src, /connectAuthEmulator/);
  // The local sign-in throws when not enabled.
  assert.match(src, /if \(!LOCAL_DEV_AUTH\)/);
});

test('ReactMarkdown renders health summary Markdown safely without executing or emitting raw HTML', () => {
  const md = [
    '### Health Score: 78/100',
    '',
    'Reviewed **5 of 17** open PRs. Check `package.json`.',
    '',
    '- [PR #1](https://github.com/octo/app/pull/1)',
    '- [bad](javascript:alert(1))',
    '',
    '<script>alert("xss")</script>',
    '<img src=x onerror=alert(1) />',
  ].join('\n');

  const html = renderToStaticMarkup(
    React.createElement(ReactMarkdown, { urlTransform: safeMarkdownUrlTransform }, md),
  );
  assert.match(html, /<h3>Health Score: 78\/100<\/h3>/);
  assert.match(html, /<strong>5 of 17<\/strong>/);
  assert.match(html, /<code>package\.json<\/code>/);
  assert.match(html, /href="https:\/\/github\.com\/octo\/app\/pull\/1"/);
  assert.doesNotMatch(html, /javascript:/i);
  assert.doesNotMatch(html, /<script/i);
  assert.doesNotMatch(html, /<img/i);
  assert.match(html, /&lt;script&gt;/);
});
