// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

/**
 * Client-side helpers for Dependency Health, Coverage Gaps, Breaking Changes,
 * and Test Scaffolding URL prefill:
 * defensive secret masking, grade/verdict/severity metadata, risk sorting,
 * and deterministic masked Markdown report generation.
 */
import { formatMaskedPreview } from './securityScan.js';

const TOKEN_PATTERN =
  /\b(ghp_[A-Za-z0-9]{10,}|gho_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|sk-[A-Za-z0-9_-]{12,}|AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16,}|xox[baprs]-[A-Za-z0-9-]{10,})\b/g;

const ASSIGNMENT_SECRET_PATTERN =
  /\b(api[_-]?key|secret|token|password|passwd|auth[_-]?token|private[_-]?key)\b(\s*[:=]\s*['"`]?)([^\s'"`,;]{6,})(['"`]?)/gi;

/**
 * Defensively mask secret-like tokens inside code snippets or text lines
 * using formatMaskedPreview from securityScan.js.
 */
export function maskSensitiveSnippet(value) {
  if (value === null || value === undefined) return '';
  let text = String(value);
  if (!text) return '';

  text = text.replace(TOKEN_PATTERN, (match) => formatMaskedPreview(match));
  text = text.replace(
    ASSIGNMENT_SECRET_PATTERN,
    (_full, key, sep, secretVal, closingQuote) =>
      `${key}${sep}${formatMaskedPreview(secretVal)}${closingQuote}`
  );
  return text;
}

/**
 * Return UI metadata ({ grade, label, badgeType, colorClass, textClass })
 * for Dependency Health grades A–F.
 */
export function getGradeMeta(grade, score = null) {
  const normalized = String(grade ?? '').trim().toUpperCase();
  let resolved = ['A', 'B', 'C', 'D', 'F'].includes(normalized) ? normalized : '';

  if (!resolved && score !== null && score !== undefined && Number.isFinite(Number(score))) {
    const num = Number(score);
    if (num >= 90) resolved = 'A';
    else if (num >= 80) resolved = 'B';
    else if (num >= 70) resolved = 'C';
    else if (num >= 55) resolved = 'D';
    else resolved = 'F';
  }

  if (!resolved) resolved = 'C';

  const map = {
    A: {
      grade: 'A',
      label: 'A (Healthy)',
      badgeType: 'success',
      colorClass: 'text-green-400 border-green-500/30 bg-green-500/10',
      textClass: 'text-green-400',
    },
    B: {
      grade: 'B',
      label: 'B (Good)',
      badgeType: 'info',
      colorClass: 'text-cyan-400 border-cyan-500/30 bg-cyan-500/10',
      textClass: 'text-cyan-400',
    },
    C: {
      grade: 'C',
      label: 'C (Fair)',
      badgeType: 'warning',
      colorClass: 'text-yellow-400 border-yellow-500/30 bg-yellow-500/10',
      textClass: 'text-yellow-400',
    },
    D: {
      grade: 'D',
      label: 'D (Poor)',
      badgeType: 'warning',
      colorClass: 'text-orange-400 border-orange-500/30 bg-orange-500/10',
      textClass: 'text-orange-400',
    },
    F: {
      grade: 'F',
      label: 'F (Critical)',
      badgeType: 'critical',
      colorClass: 'text-red-400 border-red-500/30 bg-red-500/10',
      textClass: 'text-red-400',
    },
  };

  return map[resolved];
}

/**
 * Return UI metadata ({ label, badgeType, colorClass }) for Breaking Changes verdict:
 * 'No breaking changes', 'Review', or 'Likely breaking'.
 */
export function getBreakingVerdictMeta(verdict) {
  const normalized = String(verdict ?? '').trim().toLowerCase();

  if (
    normalized === 'likely breaking' ||
    normalized === 'likely_breaking' ||
    normalized === 'breaking' ||
    normalized === 'block' ||
    normalized === 'fail'
  ) {
    return {
      label: 'Likely breaking',
      badgeType: 'critical',
      colorClass: 'text-red-400 border-red-500/30 bg-red-500/10',
    };
  }

  if (
    normalized === 'review' ||
    normalized === 'risky' ||
    normalized === 'warn' ||
    normalized === 'warning'
  ) {
    return {
      label: 'Review',
      badgeType: 'warning',
      colorClass: 'text-yellow-400 border-yellow-500/30 bg-yellow-500/10',
    };
  }

  return {
    label: 'No breaking changes',
    badgeType: 'success',
    colorClass: 'text-green-400 border-green-500/30 bg-green-500/10',
  };
}

const VULN_SEVERITY_WEIGHT = {
  critical: 5,
  high: 4,
  medium: 3,
  moderate: 3,
  low: 2,
  info: 1,
};

const BEHIND_WEIGHT = {
  major: 3,
  minor: 2,
  patch: 1,
  none: 0,
};

function extractVulnerabilityIds(pkg) {
  const list = Array.isArray(pkg?.vulnerabilities)
    ? pkg.vulnerabilities
    : Array.isArray(pkg?.cves)
      ? pkg.cves
      : [];
  const ids = [];
  for (const item of list) {
    if (typeof item === 'string') {
      ids.push(item);
    } else if (item && typeof item === 'object') {
      if (item.id) ids.push(item.id);
      if (item.cve) ids.push(item.cve);
      if (item.ghsaId) ids.push(item.ghsaId);
      if (Array.isArray(item.aliases)) ids.push(...item.aliases);
    }
  }
  return [...new Set(ids.map((id) => String(id).trim()).filter(Boolean))];
}

function getMaxVulnWeight(pkg) {
  const list = Array.isArray(pkg?.vulnerabilities) ? pkg.vulnerabilities : [];
  let maxWeight = 0;
  for (const item of list) {
    if (item && typeof item === 'object' && item.severity) {
      const w = VULN_SEVERITY_WEIGHT[String(item.severity).toLowerCase()] || 2;
      if (w > maxWeight) maxWeight = w;
    }
  }
  if (maxWeight === 0 && extractVulnerabilityIds(pkg).length > 0) {
    maxWeight = 3;
  }
  if (pkg?.severity) {
    const w = VULN_SEVERITY_WEIGHT[String(pkg.severity).toLowerCase()] || 0;
    if (w > maxWeight) maxWeight = w;
  }
  return maxWeight;
}

/**
 * Normalize a dependency package entry from backend reports.
 */
export function normalizeDepPackage(pkg, index = 0) {
  const name = pkg?.name || pkg?.package || pkg?.packageName || `package-${index}`;
  const current = pkg?.current || pkg?.currentVersion || pkg?.current_version || pkg?.installedVersion || pkg?.version || '—';
  const latest = pkg?.latest || pkg?.latestVersion || pkg?.latest_version || '—';
  const behindRaw = String(pkg?.behind || pkg?.behindType || pkg?.behind_type || pkg?.updateType || '').trim().toLowerCase();
  const behind = ['major', 'minor', 'patch'].includes(behindRaw) ? behindRaw : '';
  const vulnerabilities = extractVulnerabilityIds(pkg);
  const vulnFixed = Array.isArray(pkg?.vulnerabilities)
    ? pkg.vulnerabilities.find((v) => v && typeof v === 'object' && (v.fixedVersion || v.fixed_version))
    : null;
  const fixedVersion =
    pkg?.fixed ||
    pkg?.fixedVersion ||
    pkg?.fixed_version ||
    pkg?.patchedVersion ||
    vulnFixed?.fixedVersion ||
    vulnFixed?.fixed_version ||
    '';
  const license = pkg?.license || 'Unknown';
  const isDeprecated = Boolean(pkg?.deprecated || pkg?.isDeprecated || pkg?.is_deprecated);
  const monthsSinceRelease = Number(
    pkg?.monthsSinceRelease ?? pkg?.monthsSinceLastPublish ?? pkg?.months_since_publish ?? pkg?.staleMonths
  );
  const isUnmaintained = Boolean(
    pkg?.unmaintained ||
      pkg?.isUnmaintained ||
      pkg?.is_unmaintained ||
      pkg?.possiblyUnmaintained ||
      pkg?.possibly_unmaintained ||
      (Number.isFinite(monthsSinceRelease) && monthsSinceRelease > 24)
  );
  const maintenance =
    pkg?.maintenance ||
    pkg?.maintenanceStatus ||
    (isDeprecated ? 'Deprecated' : isUnmaintained ? 'Unmaintained (>24m)' : 'Active');
  const suggestedUpgrade =
    pkg?.suggestedUpgrade ||
    pkg?.suggested_upgrade ||
    pkg?.upgrade ||
    (fixedVersion ? `${name}@${fixedVersion}` : latest && latest !== '—' && latest !== current ? `${name}@${latest}` : '—');
  const maxVulnWeight = getMaxVulnWeight(pkg);

  return {
    id: pkg?.id || `${name}-${pkg?.ecosystem || ''}-${pkg?.manifest || index}`,
    name,
    ecosystem: pkg?.ecosystem || '',
    manifest: pkg?.manifest || pkg?.file || '',
    current,
    latest,
    behind,
    vulnerabilities,
    fixedVersion,
    license,
    maintenance,
    warning: pkg?.warning || pkg?.deprecationMessage || '',
    isDeprecated,
    isUnmaintained,
    suggestedUpgrade,
    maxVulnWeight,
    isOutdated: Boolean(pkg?.outdated || pkg?.isOutdated || behind),
    hasUnknownLicense:
      Boolean(pkg?.unknownLicense) ||
      String(pkg?.licenseRisk || '').toLowerCase() === 'unknown' ||
      !pkg?.license ||
      String(license).toLowerCase() === 'unknown',
  };
}

/**
 * Sort dependency packages highest risk first:
 * vulnerable -> deprecated -> unmaintained -> behind (major > minor > patch) -> name.
 */
export function sortDepPackagesByRisk(packages) {
  const normalized = (Array.isArray(packages) ? packages : []).map((p, idx) => normalizeDepPackage(p, idx));
  return normalized.sort((a, b) => {
    if (b.maxVulnWeight !== a.maxVulnWeight) return b.maxVulnWeight - a.maxVulnWeight;
    if (b.vulnerabilities.length !== a.vulnerabilities.length) {
      return b.vulnerabilities.length - a.vulnerabilities.length;
    }
    if (a.isDeprecated !== b.isDeprecated) return a.isDeprecated ? -1 : 1;
    if (a.isUnmaintained !== b.isUnmaintained) return a.isUnmaintained ? -1 : 1;
    const behindDiff = (BEHIND_WEIGHT[b.behind] || 0) - (BEHIND_WEIGHT[a.behind] || 0);
    if (behindDiff !== 0) return behindDiff;
    return a.name.localeCompare(b.name);
  });
}

const COVERAGE_STATUS_ORDER = {
  uncovered: 0,
  possibly_covered: 1,
  covered: 2,
};

export function normalizeCoverageStatus(rawStatus) {
  const s = String(rawStatus ?? '').trim().toLowerCase().replace(/[\s-]+/g, '_');
  if (s === 'covered') return 'covered';
  if (s === 'possibly_covered' || s === 'partial' || s === 'possibly') return 'possibly_covered';
  return 'uncovered';
}

export function getCoverageStatusMeta(status) {
  const key = normalizeCoverageStatus(status);
  if (key === 'covered') {
    return { key, label: 'Covered', badgeType: 'success' };
  }
  if (key === 'possibly_covered') {
    return { key, label: 'Possibly covered', badgeType: 'warning' };
  }
  return { key, label: 'Uncovered', badgeType: 'critical' };
}

export function sortCoverageFunctions(functionsList) {
  const list = Array.isArray(functionsList) ? [...functionsList] : [];
  return list.sort((a, b) => {
    const statusA = COVERAGE_STATUS_ORDER[normalizeCoverageStatus(a?.status)] ?? 0;
    const statusB = COVERAGE_STATUS_ORDER[normalizeCoverageStatus(b?.status)] ?? 0;
    if (statusA !== statusB) return statusA - statusB;
    const fileCmp = String(a?.file || '').localeCompare(String(b?.file || ''));
    if (fileCmp !== 0) return fileCmp;
    return (Number(a?.line) || 0) - (Number(b?.line) || 0);
  });
}

const BREAKING_SEVERITY_ORDER = {
  breaking: 0,
  risky: 1,
  info: 2,
};

export function getBreakingSeverityMeta(severity) {
  const normalized = String(severity ?? '').trim().toLowerCase();
  if (normalized === 'breaking' || normalized === 'critical' || normalized === 'high') {
    return { key: 'breaking', label: 'Breaking', badgeType: 'critical' };
  }
  if (normalized === 'risky' || normalized === 'warning' || normalized === 'medium') {
    return { key: 'risky', label: 'Risky', badgeType: 'warning' };
  }
  return { key: 'info', label: 'Info', badgeType: 'info' };
}

export function sortBreakingFindings(findings) {
  const list = Array.isArray(findings) ? [...findings] : [];
  return list.sort((a, b) => {
    const sevA = BREAKING_SEVERITY_ORDER[getBreakingSeverityMeta(a?.severity).key] ?? 2;
    const sevB = BREAKING_SEVERITY_ORDER[getBreakingSeverityMeta(b?.severity).key] ?? 2;
    if (sevA !== sevB) return sevA - sevB;
    const fileCmp = String(a?.file || '').localeCompare(String(b?.file || ''));
    if (fileCmp !== 0) return fileCmp;
    return (Number(a?.line) || 0) - (Number(b?.line) || 0);
  });
}

/**
 * Parse ?repo=, ?file=, ?function= URL query params for TestScaffolding prefill.
 */
export function parseTestScaffoldSearchParams(search) {
  const params = search instanceof URLSearchParams ? search : new URLSearchParams(search || '');
  return {
    repo: params.get('repo') || '',
    filePath: params.get('file') || '',
    functionName: params.get('function') || '',
  };
}

/**
 * Build deterministic Markdown report for Dependency Health with defensive secret masking.
 */
export function buildDepHealthMarkdown(report, repo) {
  const safe = report && typeof report === 'object' ? report : {};
  const score = Number.isFinite(Number(safe.score ?? safe.healthScore))
    ? Number(safe.score ?? safe.healthScore)
    : 0;
  const gradeMeta = getGradeMeta(safe.grade, score);
  const packages = sortDepPackagesByRisk(safe.packages || safe.dependencies);
  const counts = safe.counts || safe.summary || {};

  const vulnerable = counts.vulnerable ?? safe.vulnerableCount ?? packages.filter((p) => p.vulnerabilities.length > 0).length;
  const outdated = counts.outdated ?? safe.outdatedCount ?? packages.filter((p) => p.isOutdated).length;
  const deprecated = counts.deprecated ?? safe.deprecatedCount ?? packages.filter((p) => p.isDeprecated).length;
  const unmaintained =
    counts.unmaintained ??
    counts.possiblyUnmaintained ??
    safe.possiblyUnmaintainedCount ??
    packages.filter((p) => p.isUnmaintained).length;
  const unknownLicense =
    counts.unknownLicense ?? safe.unknownLicenseCount ?? packages.filter((p) => p.hasUnknownLicense).length;

  const lines = [
    `## 📦 Dependency Health Report — ${repo || safe.repo || 'Repository'}`.trim(),
    '',
    `- **Health Score:** ${score}/100 (Grade **${gradeMeta.grade}**)`,
    `- **Summary:** ${vulnerable} vulnerable, ${outdated} outdated, ${deprecated} deprecated, ${unmaintained} unmaintained (>24m), ${unknownLicense} unknown license`,
  ];

  if (safe.branch) {
    lines.push(`- **Branch:** \`${maskSensitiveSnippet(safe.branch)}\``);
  }

  const aiActions = Array.isArray(safe.aiActions)
    ? safe.aiActions
    : Array.isArray(safe.aiSummary?.topActions)
      ? safe.aiSummary.topActions
      : [];
  if (aiActions.length > 0) {
    lines.push('', '### Top Recommended Actions');
    aiActions.slice(0, 5).forEach((action, idx) => {
      const text = typeof action === 'string' ? action : action?.action || action?.title || JSON.stringify(action);
      lines.push(`${idx + 1}. ${maskSensitiveSnippet(text)}`);
    });
  }

  if (packages.length === 0) {
    lines.push('', 'No dependencies found.');
    return lines.join('\n');
  }

  lines.push('', '### Packages (Risk-Sorted)', '');
  lines.push('| Package | Current | Latest | Behind | Vulnerabilities | Fixed | License | Maintenance | Suggested Upgrade |');
  lines.push('| --- | --- | --- | --- | --- | --- | --- | --- | --- |');
  for (const pkg of packages) {
    const vulns = pkg.vulnerabilities.length > 0 ? pkg.vulnerabilities.join(', ') : '—';
    const behind = pkg.behind || '—';
    lines.push(
      `| ${maskSensitiveSnippet(pkg.name)} | ${pkg.current} | ${pkg.latest} | ${behind} | ${vulns} | ${pkg.fixedVersion || '—'} | ${pkg.license} | ${pkg.maintenance} | ${maskSensitiveSnippet(pkg.suggestedUpgrade)} |`
    );
  }

  return lines.join('\n');
}

/**
 * Build deterministic Markdown report for PR Test Coverage Gaps with defensive secret masking.
 */
export function buildCoverageGapMarkdown(report, repo, prNumber) {
  const safe = report && typeof report === 'object' ? report : {};
  const gapScore = Number.isFinite(Number(safe.gapScore ?? safe.uncoveredPercent))
    ? Number(safe.gapScore ?? safe.uncoveredPercent)
    : 0;
  const counts = safe.counts || {};
  const items = sortCoverageFunctions(safe.functions || safe.gaps || safe.items || safe.findings || safe.symbols || []);

  const totalChanged = counts.totalChanged ?? counts.total ?? items.length;
  const covered = counts.covered ?? items.filter((f) => normalizeCoverageStatus(f.status) === 'covered').length;
  const possiblyCovered =
    counts.possiblyCovered ?? items.filter((f) => normalizeCoverageStatus(f.status) === 'possibly_covered').length;
  const uncovered = counts.uncovered ?? items.filter((f) => normalizeCoverageStatus(f.status) === 'uncovered').length;

  const lines = [
    `## 🧪 Test Coverage Gaps — ${repo || safe.repo || 'Repository'} PR #${prNumber ?? safe.prNumber ?? ''}`.trim(),
    '',
    `- **Gap Score:** ${gapScore}% uncovered`,
    `- **Changed Functions:** ${totalChanged} total (${covered} covered, ${possiblyCovered} possibly covered, ${uncovered} uncovered)`,
    '',
    '_Note: Heuristic matching detects test references by function name and modified test files; indirect or integration coverage may be marked as Uncovered or Possibly covered._',
  ];

  if (items.length === 0) {
    lines.push('', 'No changed functions detected in this PR.');
    return lines.join('\n');
  }

  lines.push('', '### Changed Functions');
  for (const fn of items) {
    const statusMeta = getCoverageStatusMeta(fn.status);
    const name = maskSensitiveSnippet(fn.name || fn.functionName || fn.function || fn.symbol || 'anonymous');
    const location = fn.line ? `${fn.file}:${fn.line}` : fn.file || 'unknown';
    lines.push(`- **[${statusMeta.label}] \`${name}\`** — \`${location}\``);
    if (fn.riskHint) {
      lines.push(`  - Risk hint: ${maskSensitiveSnippet(fn.riskHint)}`);
    }
    const outline = fn.aiTestOutline || fn.suggestedTestOutline || fn.testOutline || fn.suggestedOutline;
    if (outline) {
      lines.push(`  - Suggested test outline: ${maskSensitiveSnippet(outline)}`);
    }
  }

  return lines.join('\n');
}

/**
 * Build deterministic Markdown report for PR Breaking Changes with defensive secret masking.
 */
export function buildBreakingChangeMarkdown(report, repo, prNumber) {
  const safe = report && typeof report === 'object' ? report : {};
  const verdictMeta = getBreakingVerdictMeta(safe.verdict);
  const findings = sortBreakingFindings(safe.findings || safe.changes || safe.breakingChanges || []);
  const counts = safe.counts || {};

  const breakingCount =
    counts.breaking ?? findings.filter((f) => getBreakingSeverityMeta(f.severity).key === 'breaking').length;
  const riskyCount =
    counts.risky ?? findings.filter((f) => getBreakingSeverityMeta(f.severity).key === 'risky').length;
  const infoCount =
    counts.info ?? findings.filter((f) => getBreakingSeverityMeta(f.severity).key === 'info').length;

  const lines = [
    `## ⚠️ Breaking Change Report — ${repo || safe.repo || 'Repository'} PR #${prNumber ?? safe.prNumber ?? ''}`.trim(),
    '',
    `- **Verdict:** ${verdictMeta.label}`,
    `- **Findings:** ${breakingCount} breaking, ${riskyCount} risky, ${infoCount} info`,
  ];

  const semverBump = safe.aiSummary?.semverBump || safe.aiSummary?.recommendedBump || safe.semverBump;
  const migrationNotes = safe.aiSummary?.migrationNotes || safe.aiSummary?.overview || safe.migrationNotes;
  const migrationSteps = Array.isArray(safe.aiSummary?.migrationSteps) ? safe.aiSummary.migrationSteps : [];
  if (semverBump) {
    lines.push(`- **Recommended Semver Bump:** \`${semverBump}\``);
  }
  if (migrationNotes) {
    lines.push('', '### AI Migration Notes', '', maskSensitiveSnippet(migrationNotes));
  }
  if (migrationSteps.length > 0) {
    lines.push('', ...migrationSteps.map((step) => `- ${maskSensitiveSnippet(step)}`));
  }

  if (findings.length === 0) {
    lines.push('', '✅ No breaking changes detected.');
    return lines.join('\n');
  }

  lines.push('', '### Findings');
  for (const item of findings) {
    const sevMeta = getBreakingSeverityMeta(item.severity);
    const location = item.line ? `${item.file}:${item.line}` : item.file || 'unknown';
    const title = maskSensitiveSnippet(item.title || item.symbol || item.kind || 'API change');
    lines.push(`- **[${sevMeta.label}] ${title}** — \`${location}\``);
    const affectedRaw = item.affected ?? item.affectedFiles;
    const affectedText = Array.isArray(affectedRaw) ? affectedRaw.join(', ') : affectedRaw;
    if (affectedText) {
      lines.push(`  - Affected: ${maskSensitiveSnippet(affectedText)}`);
    }
    if (item.stillReferenced !== undefined && item.stillReferenced !== null) {
      lines.push(`  - Still referenced in repo: ${item.stillReferenced ? 'Yes' : 'No'}`);
    }
    const beforeSnippet = item.beforeSnippet || item.before;
    const afterSnippet = item.afterSnippet || item.after;
    if (beforeSnippet) {
      lines.push(`  - Before: \`${maskSensitiveSnippet(beforeSnippet).replace(/`/g, "'")}\``);
    }
    if (afterSnippet) {
      lines.push(`  - After: \`${maskSensitiveSnippet(afterSnippet).replace(/`/g, "'")}\``);
    }
    if (item.migrationNote) {
      lines.push(`  - Migration: ${maskSensitiveSnippet(item.migrationNote)}`);
    }
  }

  return lines.join('\n');
}
