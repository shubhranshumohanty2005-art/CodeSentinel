import test from 'node:test';
import assert from 'node:assert/strict';
import {
  formatMaskedPreview,
  getVerdictMeta,
  groupFindingsBySeverity,
  countTotalFindings,
  buildSecurityMarkdown,
} from './securityScan.js';
import { validatePositiveNumberInput } from './aiConsent.js';

test('formatMaskedPreview masks secrets with first 4 + asterisks + last 2 and hides short values', () => {
  assert.equal(formatMaskedPreview(''), '');
  assert.equal(formatMaskedPreview(null), '');
  assert.equal(formatMaskedPreview(undefined), '');

  const rawSecret = 'ghp_SuperSecretTokenValue99';
  const masked = formatMaskedPreview(rawSecret);
  assert.ok(masked.startsWith('ghp_'));
  assert.ok(masked.endsWith('99'));
  assert.ok(masked.includes('****'));
  assert.equal(masked.includes('SuperSecretTokenValue'), false);

  // Short values must never expose the full secret
  assert.equal(formatMaskedPreview('abc'), '****');
  assert.equal(formatMaskedPreview('123456'), '****');
  const medMasked = formatMaskedPreview('12345678');
  assert.equal(medMasked, '12****78');
  assert.equal(medMasked.includes('3456'), false);
});

test('validatePositiveNumberInput handles PR number validation edge cases', () => {
  assert.ok(validatePositiveNumberInput('', 'PR number'));
  assert.ok(validatePositiveNumberInput('   ', 'PR number'));
  assert.ok(validatePositiveNumberInput('0', 'PR number'));
  assert.ok(validatePositiveNumberInput('-12', 'PR number'));
  assert.ok(validatePositiveNumberInput('12.5', 'PR number'));
  assert.ok(validatePositiveNumberInput('abc', 'PR number'));
  assert.equal(validatePositiveNumberInput('1', 'PR number'), null);
  assert.equal(validatePositiveNumberInput(' 42 ', 'PR number'), null);
});

test('getVerdictMeta maps Safe, Review, Block and falls back to riskScore', () => {
  const safe = getVerdictMeta('Safe', 10);
  assert.equal(safe.label, 'Safe');
  assert.equal(safe.badgeType, 'success');
  assert.ok(safe.colorClass.includes('green'));

  const review = getVerdictMeta('review', 45);
  assert.equal(review.label, 'Review');
  assert.equal(review.badgeType, 'warning');
  assert.ok(review.colorClass.includes('yellow'));

  const block = getVerdictMeta('BLOCK', 90);
  assert.equal(block.label, 'Block');
  assert.equal(block.badgeType, 'critical');
  assert.ok(block.colorClass.includes('red'));

  assert.equal(getVerdictMeta(undefined, 15).label, 'Safe');
  assert.equal(getVerdictMeta(undefined, 40).label, 'Review');
  assert.equal(getVerdictMeta(undefined, 80).label, 'Block');
});

test('groupFindingsBySeverity normalizes secrets, patterns, and dependencies into severity buckets', () => {
  const rawToken = 'sk-live-very-secret-test-value-xy';
  const report = {
    secrets: [
      {
        title: 'OpenAI/Stripe Key',
        severity: 'critical',
        file: 'src/config.js',
        line: 14,
        preview: rawToken,
        fixSuggestion: 'Move to process.env.API_KEY',
      },
    ],
    patterns: [
      {
        rule: 'dangerous-eval',
        severity: 'high',
        file: 'src/eval.js',
        line: 7,
        snippet: 'eval(userInput)',
        fixSuggestion: 'Use JSON.parse instead of eval',
      },
      {
        rule: 'http-url',
        severity: 'info',
        file: 'README.md',
        line: 3,
        snippet: 'http://example.com',
      },
    ],
    dependencies: [
      {
        package: 'lodash',
        version: '4.17.20',
        fixedVersion: '4.17.21',
        cveIds: ['CVE-2021-23337'],
        severity: 'medium',
        file: 'package-lock.json',
      },
      {
        package: 'debug',
        version: '2.6.8',
        fixedVersion: '2.6.9',
        ghsaId: 'GHSA-gxpj-cx7g-858c',
        severity: 'low',
        file: 'package-lock.json',
      },
    ],
  };

  const grouped = groupFindingsBySeverity(report);
  assert.equal(countTotalFindings(grouped), 5);
  assert.equal(grouped.critical.length, 1);
  assert.equal(grouped.high.length, 1);
  assert.equal(grouped.medium.length, 1);
  assert.equal(grouped.low.length, 1);
  assert.equal(grouped.info.length, 1);

  const secret = grouped.critical[0];
  assert.equal(secret.category, 'Secret');
  assert.equal(secret.file, 'src/config.js');
  assert.equal(secret.line, 14);
  assert.equal(secret.preview.includes('very-secret-test'), false);
  assert.ok(secret.preview.startsWith('sk-l'));
  assert.ok(secret.preview.endsWith('xy'));

  const pattern = grouped.high[0];
  assert.equal(pattern.category, 'Pattern');
  assert.equal(pattern.snippet, 'eval(userInput)');

  const dep = grouped.medium[0];
  assert.equal(dep.category, 'Dependency');
  assert.deepEqual(dep.cveIds, ['CVE-2021-23337']);
  assert.equal(dep.fixedVersion, '4.17.21');
});

test('buildSecurityMarkdown generates deterministic masked Markdown and never leaks raw test secrets', () => {
  const rawTestSecret = 'ghp_TESTRAWSECRET9876543210AB';
  const report = {
    riskScore: 82,
    verdict: 'Block',
    filesScanned: 5,
    filesSkipped: 1,
    aiSummary: {
      overview: 'Critical exposed token and outdated dependency detected.',
    },
    secrets: [
      {
        title: 'GitHub PAT',
        severity: 'critical',
        file: '.env.sample',
        line: 2,
        preview: rawTestSecret,
        fixSuggestion: 'Revoke token and replace with placeholder.',
      },
    ],
    patterns: [],
    dependencies: [
      {
        package: 'axios',
        version: '0.21.1',
        fixedVersion: '1.6.0',
        cveIds: ['CVE-2023-45857'],
        severity: 'high',
        file: 'package.json',
      },
    ],
  };

  const md1 = buildSecurityMarkdown(report, 'acme/web', 19);
  const md2 = buildSecurityMarkdown(report, 'acme/web', 19);

  assert.equal(md1, md2);
  assert.ok(md1.includes('acme/web PR #19'));
  assert.ok(md1.includes('Block'));
  assert.ok(md1.includes('82/100'));
  assert.ok(md1.includes('CVE-2023-45857'));
  assert.ok(md1.includes('ghp_************AB'));
  assert.equal(md1.includes(rawTestSecret), false);
  assert.equal(md1.includes('TESTRAWSECRET'), false);

  const emptyMd = buildSecurityMarkdown({ riskScore: 0, verdict: 'Safe', secrets: [], patterns: [], dependencies: [] }, 'acme/web', 20);
  assert.ok(emptyMd.includes('Safe'));
  assert.ok(emptyMd.includes('No security issues found'));
});
