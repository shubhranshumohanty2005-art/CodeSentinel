// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

const DEFAULT_FALLBACK_NOTICE =
  'AI summary generation was temporarily unavailable, so a rule-based summary was computed from the reviewed data. You can retry the AI summary without re-reviewing PRs.';

function toNonNegInt(value) {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) {
    return null;
  }
  return Math.floor(value);
}

export function getFailedPRs(report) {
  if (!report || typeof report !== 'object') {
    return [];
  }
  if (Array.isArray(report.failedPRs) && report.failedPRs.length > 0) {
    return report.failedPRs;
  }
  if (Array.isArray(report.prReviews)) {
    return report.prReviews.filter((pr) => pr && typeof pr === 'object' && Boolean(pr.error));
  }
  return [];
}

export function getHealthCounts(report) {
  if (!report || typeof report !== 'object') {
    return {
      reviewed: 0,
      total: null,
      failed: 0,
      unreviewed: 0,
      cached: 0,
      issues: 0,
      prsTruncated: false,
      issuesTruncated: false,
      selectionNote: '',
    };
  }

  const failedList = getFailedPRs(report);
  const explicitFailed = toNonNegInt(report.failedPRCount);
  const failed = explicitFailed ?? failedList.length;

  const hasExplicitCounts =
    report.totalOpenPRs !== undefined ||
    report.failedPRCount !== undefined ||
    report.cachedPRCount !== undefined;

  const explicitReviewed = toNonNegInt(report.openPRCount);
  let reviewed = 0;
  if (explicitReviewed !== null) {
    reviewed = explicitReviewed;
  } else if (Array.isArray(report.prReviews)) {
    reviewed = report.prReviews.filter((pr) => pr && !pr.error).length;
  }

  if (
    !hasExplicitCounts &&
    Array.isArray(report.prReviews) &&
    failedList.length > 0 &&
    explicitReviewed === report.prReviews.length
  ) {
    reviewed = Math.max(0, reviewed - failedList.length);
  }

  const total = toNonNegInt(report.totalOpenPRs);
  const explicitUnreviewed = toNonNegInt(report.unreviewedPRCount);
  const unreviewed = explicitUnreviewed ?? (total !== null ? Math.max(0, total - reviewed - failed) : 0);
  const cached = toNonNegInt(report.cachedPRCount) ?? 0;
  const issues = toNonNegInt(report.totalOpenIssues) ?? toNonNegInt(report.openIssueCount) ?? 0;
  const selectionNote = typeof report.prSelectionNote === 'string'
    ? report.prSelectionNote.trim()
    : '';

  return {
    reviewed,
    total,
    failed,
    unreviewed,
    cached,
    issues,
    prsTruncated: report.prsTruncated === true,
    issuesTruncated: report.issuesTruncated === true,
    selectionNote,
  };
}

export function formatReviewedPRLabel(counts) {
  if (!counts || typeof counts !== 'object') {
    return '0 Open PRs Reviewed';
  }
  const reviewed = toNonNegInt(counts.reviewed) ?? 0;
  const total = toNonNegInt(counts.total);
  if (total === 0) {
    return '0 Open PRs';
  }
  if (total !== null && (total > reviewed || counts.prsTruncated)) {
    const totalLabel = counts.prsTruncated ? `${total}+` : String(total);
    return `${reviewed} of ${totalLabel} open PRs reviewed`;
  }
  return 'Open PRs Reviewed';
}

export function isSummaryFallback(report) {
  if (!report || typeof report !== 'object') {
    return false;
  }
  return (
    report.summaryFallback === true ||
    report.aiProvider === 'fallback-rule' ||
    report.aiProvider === 'none'
  );
}

export function getFallbackNoticeText(report) {
  const raw = typeof report?.summaryError === 'string' ? report.summaryError.trim() : '';
  return raw || DEFAULT_FALLBACK_NOTICE;
}
