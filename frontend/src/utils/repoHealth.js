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
    return { reviewed: 0, total: null, failed: 0, cached: 0 };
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
  const cached = toNonNegInt(report.cachedPRCount) ?? 0;

  return { reviewed, total, failed, cached };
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
