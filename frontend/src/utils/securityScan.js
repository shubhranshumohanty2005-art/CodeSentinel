// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

/**
 * Client-side helpers for PR Security Scanner:
 * defensive secret masking, verdict metadata, severity grouping,
 * and deterministic masked Markdown report generation.
 */

export const SEVERITY_ORDER = ['critical', 'high', 'medium', 'low', 'info'];

export const SEVERITY_META = {
  critical: { label: 'Critical', badgeType: 'critical', accentClass: 'text-red-400' },
  high: { label: 'High', badgeType: 'critical', accentClass: 'text-orange-400' },
  medium: { label: 'Medium', badgeType: 'warning', accentClass: 'text-yellow-400' },
  low: { label: 'Low', badgeType: 'info', accentClass: 'text-cyan-400' },
  info: { label: 'Info', badgeType: 'info', accentClass: 'text-blue-400' },
};

const SEVERITY_ALIASES = {
  critical: 'critical',
  crit: 'critical',
  high: 'high',
  error: 'high',
  medium: 'medium',
  med: 'medium',
  moderate: 'medium',
  warning: 'medium',
  warn: 'medium',
  low: 'low',
  info: 'info',
  informational: 'info',
  note: 'info',
};

/**
 * Defensively mask a secret or token preview so raw secrets are never rendered.
 * Format: first 4 chars + asterisks + last 2 chars for values >= 9 chars;
 * shorter strings are masked more aggressively so secrets are never exposed.
 */
export function formatMaskedPreview(val) {
  if (val === null || val === undefined) return '';
  const str = String(val).trim();
  if (!str) return '';

  if (str.length <= 6) {
    return '****';
  }
  if (str.length <= 8) {
    return `${str.slice(0, 2)}****${str.slice(-2)}`;
  }

  const maskCount = Math.min(Math.max(str.length - 6, 4), 12);
  return `${str.slice(0, 4)}${'*'.repeat(maskCount)}${str.slice(-2)}`;
}

/**
 * Return UI metadata ({ label, badgeType, colorClass }) for a scan verdict.
 */
export function getVerdictMeta(verdict, riskScore = 0) {
  const normalized = String(verdict ?? '').trim().toLowerCase();
  const verdictAliases = {
    safe: 'safe',
    pass: 'safe',
    approve: 'safe',
    review: 'review',
    warn: 'review',
    block: 'block',
    fail: 'block',
  };
  let resolved = verdictAliases[normalized] || '';

  if (!resolved) {
    const score = Number(riskScore);
    if (Number.isFinite(score) && score >= 70) {
      resolved = 'block';
    } else if (Number.isFinite(score) && score >= 25) {
      resolved = 'review';
    } else {
      resolved = 'safe';
    }
  }

  if (resolved === 'block') {
    return {
      label: 'Block',
      badgeType: 'critical',
      colorClass: 'text-red-400 border-red-500/30 bg-red-500/10',
    };
  }
  if (resolved === 'review') {
    return {
      label: 'Review',
      badgeType: 'warning',
      colorClass: 'text-yellow-400 border-yellow-500/30 bg-yellow-500/10',
    };
  }
  return {
    label: 'Safe',
    badgeType: 'success',
    colorClass: 'text-green-400 border-green-500/30 bg-green-500/10',
  };
}

export function normalizeSeverity(rawSeverity, fallback = 'medium') {
  const key = String(rawSeverity ?? '').trim().toLowerCase();
  return SEVERITY_ALIASES[key] || fallback;
}

function normalizeCveIds(item) {
  const candidates = [];
  if (Array.isArray(item?.cveIds)) candidates.push(...item.cveIds);
  if (Array.isArray(item?.cves)) candidates.push(...item.cves);
  if (Array.isArray(item?.aliases)) candidates.push(...item.aliases);
  for (const list of [item?.vulnerabilities, item?.advisories]) {
    if (Array.isArray(list)) {
      for (const entry of list) {
        if (typeof entry === 'string') {
          candidates.push(entry);
        } else if (entry && typeof entry === 'object') {
          if (entry.id) candidates.push(entry.id);
          if (entry.cve) candidates.push(entry.cve);
          if (Array.isArray(entry.aliases)) candidates.push(...entry.aliases);
        }
      }
    }
  }
  if (item?.cve) candidates.push(item.cve);
  if (item?.ghsaId) candidates.push(item.ghsaId);
  if (item?.ghsa) candidates.push(item.ghsa);
  if (item?.advisoryId) candidates.push(item.advisoryId);
  if (item?.id && typeof item.id === 'string' && /^(CVE|GHSA|OSV)-/i.test(item.id)) {
    candidates.push(item.id);
  }
  return [...new Set(candidates.map((id) => String(id).trim()).filter(Boolean))];
}

function normalizeLine(rawLine) {
  const parsed = Number(rawLine);
  return Number.isFinite(parsed) && parsed > 0 ? Math.trunc(parsed) : null;
}

function normalizeSecretFinding(item, index) {
  const severity = normalizeSeverity(item?.severity, 'critical');
  const rawPreview =
    item?.maskedPreview ??
    item?.masked_preview ??
    item?.maskedValue ??
    item?.masked_value ??
    item?.preview ??
    item?.match ??
    item?.value ??
    '';
  const maskedPreview = formatMaskedPreview(rawPreview);
  const file = item?.file || item?.path || item?.filename || 'unknown';
  const line = normalizeLine(item?.line ?? item?.lineNumber ?? item?.line_number ?? item?.startLine);

  return {
    id: item?.id || `secret-${index}-${file}-${line ?? 0}`,
    category: 'Secret',
    severity,
    title:
      item?.title ||
      item?.label ||
      item?.rule ||
      item?.ruleId ||
      item?.secretType ||
      item?.secret_type ||
      item?.type ||
      item?.name ||
      'Exposed Secret',
    file,
    line,
    preview: maskedPreview,
    snippet: maskedPreview,
    fixSuggestion:
      item?.fixSuggestion ||
      item?.fix_suggestion ||
      item?.fix ||
      item?.remediation ||
      item?.recommendation ||
      'Revoke and rotate this credential immediately, then move it to environment variables or a secret manager.',
    description: item?.description || item?.message || '',
    cveIds: [],
    fixedVersion: '',
    packageName: '',
    installedVersion: '',
  };
}

function normalizePatternFinding(item, index) {
  const severity = normalizeSeverity(item?.severity, 'medium');
  const file = item?.file || item?.path || item?.filename || 'unknown';
  const line = normalizeLine(item?.line ?? item?.lineNumber ?? item?.line_number ?? item?.startLine);
  const snippet = item?.redactedSnippet || item?.redacted_snippet || item?.snippet || item?.preview || item?.code || '';

  return {
    id: item?.id || `pattern-${index}-${file}-${line ?? 0}`,
    category: 'Pattern',
    severity,
    title:
      item?.title ||
      item?.label ||
      item?.rule ||
      item?.ruleId ||
      item?.rule_id ||
      item?.name ||
      item?.pattern ||
      'Risky Code Pattern',
    file,
    line,
    preview: snippet,
    snippet,
    fixSuggestion:
      item?.fixSuggestion ||
      item?.fix_suggestion ||
      item?.fix ||
      item?.remediation ||
      item?.recommendation ||
      'Refactor this pattern to use a safe, parameterized, or validated alternative.',
    description: item?.description || item?.message || '',
    cveIds: [],
    fixedVersion: '',
    packageName: '',
    installedVersion: '',
  };
}

function normalizeDependencyFinding(item, index) {
  const severity = normalizeSeverity(item?.severity, 'high');
  const packageName = item?.package || item?.packageName || item?.package_name || item?.name || '';
  const installedVersion = item?.version || item?.installedVersion || item?.installed_version || item?.currentVersion || '';
  const fixedVersion = item?.fixedVersion || item?.fixed_version || item?.patchedVersion || item?.patched_version || '';
  const cveIds = normalizeCveIds(item);
  const file = item?.file || item?.manifest || item?.path || 'dependency manifest';
  const line = normalizeLine(item?.line ?? item?.lineNumber ?? item?.line_number);
  const pkgDisplay = packageName ? `${packageName}${installedVersion ? `@${installedVersion}` : ''}` : 'Vulnerable dependency';
  const preview = item?.preview || item?.snippet || pkgDisplay;

  return {
    id: item?.id || `dependency-${index}-${packageName || file}-${line ?? 0}`,
    category: 'Dependency',
    severity,
    title: item?.title || pkgDisplay,
    file,
    line,
    preview,
    snippet: preview,
    fixSuggestion:
      item?.fixSuggestion ||
      item?.fix_suggestion ||
      item?.fix ||
      item?.remediation ||
      (fixedVersion
        ? `Upgrade ${packageName || 'dependency'} to ${fixedVersion} or later.`
        : 'Upgrade to a patched non-vulnerable version.'),
    description: item?.description || item?.summary || item?.message || '',
    cveIds,
    fixedVersion,
    packageName,
    installedVersion,
  };
}

/**
 * Normalize and group findings from secrets, patterns, and dependencies by severity.
 */
export function groupFindingsBySeverity(report) {
  const grouped = {
    critical: [],
    high: [],
    medium: [],
    low: [],
    info: [],
  };

  if (!report || typeof report !== 'object') {
    return grouped;
  }

  const secrets = Array.isArray(report.secrets) ? report.secrets : [];
  const patterns = Array.isArray(report.patterns) ? report.patterns : [];
  const dependencies = Array.isArray(report.dependencies) ? report.dependencies : [];

  secrets.forEach((item, index) => {
    const normalized = normalizeSecretFinding(item, index);
    grouped[normalized.severity].push(normalized);
  });

  patterns.forEach((item, index) => {
    const normalized = normalizePatternFinding(item, index);
    grouped[normalized.severity].push(normalized);
  });

  dependencies.forEach((item, index) => {
    const normalized = normalizeDependencyFinding(item, index);
    grouped[normalized.severity].push(normalized);
  });

  return grouped;
}

/**
 * Count total normalized findings across all severities.
 */
export function countTotalFindings(grouped) {
  return SEVERITY_ORDER.reduce((sum, sev) => sum + (grouped?.[sev]?.length || 0), 0);
}

/**
 * Deterministic client-side Markdown builder matching the masked security report.
 */
export function buildSecurityMarkdown(report, repo, prNumber) {
  const safeReport = report && typeof report === 'object' ? report : {};
  const riskScore = Number.isFinite(Number(safeReport.riskScore)) ? Number(safeReport.riskScore) : 0;
  const verdictMeta = getVerdictMeta(safeReport.verdict, riskScore);
  const grouped = groupFindingsBySeverity(safeReport);
  const totalCount = countTotalFindings(grouped);

  const secretsCount = Array.isArray(safeReport.secrets)
    ? safeReport.secrets.length
    : Number(safeReport.secretsCount ?? safeReport.counts?.secrets ?? 0);
  const patternsCount = Array.isArray(safeReport.patterns)
    ? safeReport.patterns.length
    : Number(safeReport.patternsCount ?? safeReport.counts?.patterns ?? 0);
  const dependenciesCount = Array.isArray(safeReport.dependencies)
    ? safeReport.dependencies.length
    : Number(safeReport.dependenciesCount ?? safeReport.counts?.dependencies ?? 0);

  const lines = [
    `## 🛡️ CodeSentinel Security Scan — ${repo || 'Repository'} PR #${prNumber ?? ''}`.trim(),
    '',
    `- **Verdict:** ${verdictMeta.label} (Risk Score: ${riskScore}/100)`,
    `- **Findings:** ${totalCount} total (${secretsCount} secrets, ${patternsCount} patterns, ${dependenciesCount} dependency CVEs)`,
  ];

  if (safeReport.filesScanned !== undefined || safeReport.filesSkipped !== undefined) {
    lines.push(
      `- **Files:** ${safeReport.filesScanned ?? 0} scanned, ${safeReport.filesSkipped ?? 0} skipped`
    );
  }

  const aiOverview = safeReport.aiSummary?.overview || safeReport.aiSummary?.summary || '';
  if (aiOverview) {
    lines.push('', '### AI Summary', '', aiOverview);
  }

  if (totalCount === 0) {
    lines.push('', '✅ No security issues found.');
    return lines.join('\n');
  }

  lines.push('', '### Findings by Severity');

  for (const severity of SEVERITY_ORDER) {
    const items = grouped[severity];
    if (!items || items.length === 0) continue;

    lines.push('', `#### ${severity.toUpperCase()} (${items.length})`);

    for (const item of items) {
      const location = item.line ? `${item.file}:${item.line}` : item.file;
      lines.push(`- **[${item.category}] ${item.title}** — \`${location}\``);
      if (item.category === 'Secret') {
        const masked = formatMaskedPreview(item.preview);
        if (masked) {
          lines.push(`  - Masked preview: \`${masked}\``);
        }
      } else if (item.preview) {
        lines.push(`  - Snippet: \`${String(item.preview).replace(/`/g, "'")}\``);
      }
      if (item.cveIds.length > 0) {
        lines.push(`  - Advisories: ${item.cveIds.join(', ')}`);
      }
      if (item.fixedVersion) {
        lines.push(`  - Fixed version: \`${item.fixedVersion}\``);
      }
      if (item.fixSuggestion) {
        lines.push(`  - Fix: ${item.fixSuggestion}`);
      }
    }
  }

  return lines.join('\n');
}
