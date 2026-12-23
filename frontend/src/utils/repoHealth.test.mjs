import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {
  getFailedPRs,
  getFallbackNoticeText,
  getHealthCounts,
  isSummaryFallback,
} from './repoHealth.js';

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
    cached: 1,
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
    cached: 0,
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
    cached: 0,
  });
  assert.deepEqual(getHealthCounts(null), {
    reviewed: 0,
    total: null,
    failed: 0,
    cached: 0,
  });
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
  assert.match(dashboardSrc, /of \{healthCounts\.total\} open/);
  assert.match(dashboardSrc, /isSummaryFallback\(healthReport\)/);
  assert.match(dashboardSrc, /getFallbackNoticeText\(healthReport\)/);
  assert.match(dashboardSrc, /getHealthCounts\(healthReport\)/);
  assert.doesNotMatch(dashboardSrc, /onClick=\{handleRunHealth\}/);
  assert.doesNotMatch(dashboardSrc, /onRetry=\{handleRunHealth\}/);
});
