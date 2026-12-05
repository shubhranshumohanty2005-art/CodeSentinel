import test from 'node:test';
import assert from 'node:assert/strict';
import {
  maskSensitiveSnippet,
  getGradeMeta,
  getBreakingVerdictMeta,
  sortDepPackagesByRisk,
  sortCoverageFunctions,
  sortBreakingFindings,
  parseTestScaffoldSearchParams,
  buildDepHealthMarkdown,
  buildCoverageGapMarkdown,
  buildBreakingChangeMarkdown,
} from './featureHelpers.js';

test('getGradeMeta maps grades A through F and derives from score when grade omitted', () => {
  assert.equal(getGradeMeta('a').grade, 'A');
  assert.equal(getGradeMeta('A').badgeType, 'success');
  assert.equal(getGradeMeta('B').badgeType, 'info');
  assert.equal(getGradeMeta('C').badgeType, 'warning');
  assert.equal(getGradeMeta('D').badgeType, 'warning');
  assert.equal(getGradeMeta('F').badgeType, 'critical');

  assert.equal(getGradeMeta(undefined, 95).grade, 'A');
  assert.equal(getGradeMeta(undefined, 82).grade, 'B');
  assert.equal(getGradeMeta(undefined, 74).grade, 'C');
  assert.equal(getGradeMeta(undefined, 60).grade, 'D');
  assert.equal(getGradeMeta(undefined, 40).grade, 'F');
});

test('getBreakingVerdictMeta maps No breaking changes, Review, and Likely breaking', () => {
  const clean = getBreakingVerdictMeta('No breaking changes');
  assert.equal(clean.label, 'No breaking changes');
  assert.equal(clean.badgeType, 'success');

  const review = getBreakingVerdictMeta('review');
  assert.equal(review.label, 'Review');
  assert.equal(review.badgeType, 'warning');

  const breaking = getBreakingVerdictMeta('Likely breaking');
  assert.equal(breaking.label, 'Likely breaking');
  assert.equal(breaking.badgeType, 'critical');
});

test('sortDepPackagesByRisk orders vulnerable, deprecated, unmaintained, and major updates first', () => {
  const sorted = sortDepPackagesByRisk([
    { name: 'zeta', current: '1.0.0', latest: '1.0.1', behind: 'patch' },
    { name: 'old-lib', current: '1.0.0', latest: '2.0.0', behind: 'major', unmaintained: true },
    { name: 'dep-lib', current: '1.2.0', latest: '1.2.0', deprecated: true },
    {
      name: 'vuln-lib',
      current: '4.17.20',
      latest: '4.17.21',
      behind: 'patch',
      vulnerabilities: [{ id: 'CVE-2021-23337', severity: 'high' }],
      fixed: '4.17.21',
    },
  ]);

  assert.deepEqual(
    sorted.map((p) => p.name),
    ['vuln-lib', 'dep-lib', 'old-lib', 'zeta']
  );
});

test('sortCoverageFunctions and sortBreakingFindings sort by severity/status priority', () => {
  const fns = sortCoverageFunctions([
    { name: 'fnCovered', file: 'a.js', line: 10, status: 'covered' },
    { name: 'fnUncovered', file: 'b.js', line: 5, status: 'uncovered' },
    { name: 'fnPartial', file: 'a.js', line: 2, status: 'possibly_covered' },
  ]);
  assert.deepEqual(
    fns.map((f) => f.status),
    ['uncovered', 'possibly_covered', 'covered']
  );

  const findings = sortBreakingFindings([
    { title: 'Optional param added', severity: 'info', file: 'c.ts', line: 9 },
    { title: 'Removed export', severity: 'breaking', file: 'a.ts', line: 4 },
    { title: 'Signature narrowed', severity: 'risky', file: 'b.ts', line: 7 },
  ]);
  assert.deepEqual(
    findings.map((f) => f.severity),
    ['breaking', 'risky', 'info']
  );
});

test('parseTestScaffoldSearchParams extracts repo, file, and function from query string', () => {
  const parsed = parseTestScaffoldSearchParams('?repo=acme%2Fweb&file=src%2Fauth.py&function=verify_token');
  assert.deepEqual(parsed, {
    repo: 'acme/web',
    filePath: 'src/auth.py',
    functionName: 'verify_token',
  });

  assert.deepEqual(parseTestScaffoldSearchParams(''), {
    repo: '',
    filePath: '',
    functionName: '',
  });
});

test('maskSensitiveSnippet and Markdown builders redact accidental secrets defensively', () => {
  const rawToken = 'ghp_SuperSecretTokenValue9988';
  const rawKey = 'sk-live-secret-abcdef123456';
  const rawAws = 'AKIAIOSFODNN7EXAMPLEXY';

  const maskedSnippet = maskSensitiveSnippet(`const token = "${rawToken}"`);
  assert.equal(maskedSnippet.includes('SuperSecretTokenValue'), false);
  assert.ok(maskedSnippet.includes('ghp_'));

  const maskedAws = maskSensitiveSnippet(`key = "${rawAws}"`);
  assert.equal(maskedAws.includes(rawAws), false);
  assert.ok(maskedAws.includes('AKIA'));
  assert.equal(maskSensitiveSnippet('key = "AKIA******XY"'), 'key = "AKIA******XY"');

  const depMd = buildDepHealthMarkdown(
    {
      score: 78,
      grade: 'C',
      aiActions: [`Rotate ${rawToken} before upgrading axios`],
      packages: [
        {
          name: 'axios',
          current: '0.21.1',
          latest: '1.6.0',
          behind: 'major',
          vulnerabilities: ['CVE-2023-45857'],
          fixed: '1.6.0',
          license: 'MIT',
        },
      ],
    },
    'acme/web'
  );
  assert.ok(depMd.includes('78/100'));
  assert.ok(depMd.includes('CVE-2023-45857'));
  assert.equal(depMd.includes(rawToken), false);

  const covMd = buildCoverageGapMarkdown(
    {
      gapScore: 50,
      counts: { totalChanged: 2, covered: 1, possiblyCovered: 0, uncovered: 1 },
      functions: [
        {
          name: 'authCheck',
          file: 'src/auth.js',
          line: 12,
          status: 'uncovered',
          riskHint: `Uses api_key=${rawKey}`,
        },
      ],
    },
    'acme/web',
    14
  );
  assert.ok(covMd.includes('50% uncovered'));
  assert.ok(covMd.includes('authCheck'));
  assert.equal(covMd.includes(rawKey), false);

  const brkMd = buildBreakingChangeMarkdown(
    {
      verdict: 'Likely breaking',
      aiSummary: { semverBump: 'major', migrationNotes: 'Update callers of authenticate().' },
      findings: [
        {
          severity: 'breaking',
          title: 'Removed parameter',
          file: 'src/api.ts',
          line: 22,
          affected: 'authenticate(token)',
          stillReferenced: true,
          beforeSnippet: `authenticate(api_key="${rawKey}")`,
          afterSnippet: 'authenticate(options)',
          migrationNote: 'Pass options object.',
        },
      ],
    },
    'acme/web',
    15
  );
  assert.ok(brkMd.includes('Likely breaking'));
  assert.ok(brkMd.includes('major'));
  assert.equal(brkMd.includes(rawKey), false);
});
