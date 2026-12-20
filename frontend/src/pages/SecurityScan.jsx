// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useState, useRef, useMemo } from 'react';
import PageShell from '../components/layout/PageShell';
import GlassCard from '../components/layout/GlassCard';
import { ProgressBar } from '../components/shared/Loader';
import Badge from '../components/shared/Badge';
import RiskScoreGauge from '../components/shared/RiskScoreGauge';
import EmptyState from '../components/shared/EmptyState';
import SkeletonLoader from '../components/shared/SkeletonLoader';
import RepoSelect from '../components/shared/RepoSelect';
import ErrorNotice from '../components/shared/ErrorNotice';
import ConsentCheckbox from '../components/shared/ConsentCheckbox';
import { scanPRSecurity, postSecurityScanToGithub } from '../api/client';
import { useJobStatus } from '../hooks/useJobStatus';
import { useRepos } from '../hooks/useRepos';
import { useAiConsent } from '../hooks/useAiConsent';
import { validatePositiveNumberInput } from '../utils/aiConsent';
import {
  SEVERITY_ORDER,
  SEVERITY_META,
  formatMaskedPreview,
  getVerdictMeta,
  groupFindingsBySeverity,
  countTotalFindings,
  buildSecurityMarkdown,
} from '../utils/securityScan';

function formatScanTime(report) {
  if (!report) return null;
  if (typeof report.scanTime === 'string' && report.scanTime.trim()) {
    return report.scanTime.trim();
  }
  const ms = Number(report.scanDurationMs ?? report.scanTimeMs ?? report.durationMs);
  if (!Number.isFinite(ms) || ms < 0) return null;
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(2)}s`;
}

async function copyToClipboard(text) {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return true;
  }
  return false;
}

export default function SecurityScan() {
  const { repos, loading: reposLoading, error: reposError, errorDetails: reposErrorDetails, fetchRepos } = useRepos();
  const { consented, consentRecord, setConsented } = useAiConsent();
  const consentRef = useRef(null);

  const [repo, setRepo] = useState('');
  const [prNumber, setPrNumber] = useState('');
  const [includeAi, setIncludeAi] = useState(true);
  const [fieldErrors, setFieldErrors] = useState({});
  const [loading, setLoading] = useState(false);
  const [report, setReport] = useState(null);
  const [scannedTarget, setScannedTarget] = useState({ repo: '', prNumber: '' });
  const [error, setError] = useState(null);
  const [jobId, setJobId] = useState(null);
  const [streamStatus, setStreamStatus] = useState(null);

  const [copiedReport, setCopiedReport] = useState(false);
  const [copiedFindingId, setCopiedFindingId] = useState(null);
  const [allowPostToGithub, setAllowPostToGithub] = useState(false);
  const [posting, setPosting] = useState(false);
  const [actionMsg, setActionMsg] = useState(null);

  const repoId = repo.replace('/', '_');
  const rtdbStatus = useJobStatus(repoId, jobId, loading && !streamStatus);
  const jobStatus = streamStatus || rtdbStatus;

  const groupedFindings = useMemo(() => groupFindingsBySeverity(report), [report]);
  const totalFindings = useMemo(() => countTotalFindings(groupedFindings), [groupedFindings]);
  const riskScore = Number.isFinite(Number(report?.riskScore)) ? Number(report.riskScore) : 0;
  const verdictMeta = useMemo(
    () => getVerdictMeta(report?.verdict, riskScore),
    [report?.verdict, riskScore]
  );

  const secretsCount = Array.isArray(report?.secrets)
    ? report.secrets.length
    : Number(report?.secretsCount ?? report?.counts?.secrets ?? 0);
  const patternsCount = Array.isArray(report?.patterns)
    ? report.patterns.length
    : Number(report?.patternsCount ?? report?.counts?.patterns ?? 0);
  const dependenciesCount = Array.isArray(report?.dependencies)
    ? report.dependencies.length
    : Number(report?.dependenciesCount ?? report?.counts?.dependencies ?? 0);
  const scanTimeLabel = formatScanTime(report);
  const aiOverview = report?.aiSummary?.overview || report?.aiSummary?.summary || '';
  const aiRisks = report?.aiSummary?.topRisks || report?.aiSummary?.riskHighlights || [];
  const aiSteps = report?.aiSummary?.remediationSteps || report?.aiSummary?.recommendations || [];

  const handleScan = async ({ isRetry = false } = {}) => {
    setError(null);
    const nextErrors = {};
    if (!repo) {
      nextErrors.repo = 'Please select a repository from the dropdown.';
    }
    const prErr = validatePositiveNumberInput(prNumber, 'PR number');
    if (prErr) {
      nextErrors.prNumber = prErr;
    }
    if (includeAi && !consented) {
      nextErrors.consent = 'Please tick the AI consent box before running an AI-assisted security scan.';
    }

    if (Object.keys(nextErrors).length > 0) {
      setFieldErrors(nextErrors);
      if (nextErrors.consent && consentRef.current) {
        consentRef.current.focus();
        consentRef.current.scrollIntoView?.({ behavior: 'smooth', block: 'center' });
      }
      return;
    }

    const parsedPr = parseInt(prNumber.trim(), 10);
    setFieldErrors({});
    setLoading(true);
    setActionMsg(null);
    setCopiedReport(false);
    setCopiedFindingId(null);
    setAllowPostToGithub(false);
    setReport(null);
    setStreamStatus({ status: 'queued', percent: 5, message: 'Starting PR security scan...' });

    try {
      const res = await scanPRSecurity(repo, parsedPr, {
        includeAi,
        consent: includeAi ? consentRecord : null,
        refreshToken: isRetry,
        onProgress: (p) => setStreamStatus((prev) => ({ ...(prev || {}), ...p })),
      });
      setReport(res.data.report);
      setScannedTarget({ repo, prNumber: parsedPr });
      setJobId(res.data.job_id);
      setStreamStatus(null);
    } catch (e) {
      setError(e);
      setStreamStatus(null);
    } finally {
      setLoading(false);
    }
  };

  const handleCopyReport = async () => {
    if (!report) return;
    const targetRepo = scannedTarget.repo || repo;
    const targetPr = scannedTarget.prNumber || prNumber;
    const markdown = report.markdownReport || buildSecurityMarkdown(report, targetRepo, targetPr);
    try {
      const copied = await copyToClipboard(markdown);
      if (copied) {
        setCopiedReport(true);
        setTimeout(() => setCopiedReport(false), 2500);
      } else {
        setActionMsg({ type: 'error', text: 'Clipboard access is unavailable in this browser.' });
      }
    } catch {
      setActionMsg({ type: 'error', text: 'Failed to copy report to clipboard.' });
    }
  };

  const handleCopyFix = async (finding) => {
    if (!finding?.fixSuggestion) return;
    try {
      const copied = await copyToClipboard(finding.fixSuggestion);
      if (copied) {
        setCopiedFindingId(finding.id);
        setTimeout(() => {
          setCopiedFindingId((prev) => (prev === finding.id ? null : prev));
        }, 2000);
      }
    } catch {
      setActionMsg({ type: 'error', text: 'Failed to copy fix suggestion.' });
    }
  };

  const handlePostToGithub = async () => {
    if (!allowPostToGithub || !report) return;
    const targetRepo = scannedTarget.repo || repo;
    const targetPr = scannedTarget.prNumber || parseInt(prNumber.trim(), 10);
    setPosting(true);
    setActionMsg(null);
    try {
      await postSecurityScanToGithub(targetRepo, targetPr);
      setActionMsg({ type: 'success', text: 'Masked security report posted to GitHub PR successfully!' });
    } catch (e) {
      if (e?.status === 403) {
        setActionMsg({
          type: 'error',
          text:
            e.message ||
            'Write access denied (403): Your GitHub token lacks permission to comment on this pull request.',
        });
      } else {
        setActionMsg({ type: 'error', text: e?.message || 'Failed to post security report to GitHub.' });
      }
    } finally {
      setPosting(false);
    }
  };

  return (
    <PageShell
      title="🔐 PR Security Scanner"
      subtitle="Scan pull request diffs for exposed secrets, risky code patterns, and vulnerable dependencies"
    >
      {/* Input Form */}
      <GlassCard className="mb-8">
        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
          <div className="md:col-span-2">
            <label className="text-xs text-white/40 mb-1 block">Repository</label>
            <RepoSelect
              repos={repos}
              loading={reposLoading}
              error={reposError}
              errorDetails={reposErrorDetails}
              onRetry={fetchRepos}
              value={repo}
              onChange={(val) => {
                setRepo(val);
                if (fieldErrors.repo) setFieldErrors((p) => ({ ...p, repo: null }));
              }}
              perfMarkName="security-scan-repos-dropdown-render"
            />
            {fieldErrors.repo && (
              <p role="alert" className="text-xs text-red-300 mt-1.5">{fieldErrors.repo}</p>
            )}
          </div>
          <div>
            <label htmlFor="security-pr-number-input" className="text-xs text-white/40 mb-1 block">
              PR Number
            </label>
            <input
              id="security-pr-number-input"
              type="text"
              inputMode="numeric"
              placeholder="#123"
              value={prNumber}
              aria-invalid={Boolean(fieldErrors.prNumber)}
              onChange={(e) => {
                setPrNumber(e.target.value);
                if (fieldErrors.prNumber) setFieldErrors((p) => ({ ...p, prNumber: null }));
              }}
              className="glass-input w-full"
            />
            {fieldErrors.prNumber && (
              <p role="alert" className="text-xs text-red-300 mt-1.5">{fieldErrors.prNumber}</p>
            )}
          </div>
        </div>

        <label className="mt-4 inline-flex items-center gap-2.5 text-sm text-white/80 cursor-pointer select-none">
          <input
            type="checkbox"
            checked={includeAi}
            onChange={(e) => {
              const checked = e.target.checked;
              setIncludeAi(checked);
              if (!checked && fieldErrors.consent) {
                setFieldErrors((p) => ({ ...p, consent: null }));
              }
            }}
            className="accent-accent rounded focus:ring-2 focus:ring-accent focus:outline-none"
          />
          <span>Include AI summary &amp; fix suggestions</span>
        </label>

        {includeAi ? (
          <ConsentCheckbox
            className="mt-4"
            checked={consented}
            inputRef={consentRef}
            error={fieldErrors.consent}
            onChange={(checked) => {
              setConsented(checked);
              if (checked && fieldErrors.consent) {
                setFieldErrors((p) => ({ ...p, consent: null }));
              }
            }}
          />
        ) : (
          <p className="mt-3 text-xs text-white/50">
            AI summary disabled — running deterministic secret, pattern, and dependency CVE checks only.
          </p>
        )}

        <button
          type="button"
          onClick={() => handleScan({ isRetry: false })}
          disabled={loading}
          className="btn-accent mt-4 disabled:opacity-50"
        >
          {loading ? 'Scanning...' : 'Scan PR'}
        </button>
      </GlassCard>

      {/* Progress bar */}
      {jobStatus && jobStatus.status !== 'done' && (
        <GlassCard className="mb-6">
          <ProgressBar
            percent={jobStatus.percent || 0}
            status={jobStatus.status}
            message={jobStatus.message}
          />
        </GlassCard>
      )}

      {/* Error */}
      {error && (
        <div className="mb-6">
          <ErrorNotice error={error} onRetry={() => handleScan({ isRetry: true })} />
        </div>
      )}

      {/* Results */}
      {report && (
        <div className="space-y-6">
          {/* Status banners */}
          {report.partial && (
            <div
              role="status"
              className="p-4 rounded-xl border border-amber-400/30 bg-amber-500/10 text-amber-200 text-sm"
            >
              <strong className="font-semibold">Partial security scan</strong> —{' '}
              {report.partialMessage || 'Scan results are partial to stay within free-tier limits.'}
            </div>
          )}
          {report.dependencyStatus === 'unavailable' && (
            <div
              role="status"
              className="p-4 rounded-xl border border-amber-400/30 bg-amber-500/10 text-amber-200 text-sm"
            >
              <strong className="font-semibold">Dependency check unavailable</strong>
              {report.dependencyMessage ? ` — ${report.dependencyMessage}` : ' — CVE lookup service could not be reached for this scan.'}
            </div>
          )}

          {report.aiStatus === 'unavailable' && (
            <div
              role="status"
              className="p-4 rounded-xl border border-blue-400/30 bg-blue-500/10 text-blue-200 text-sm"
            >
              {report.aiMessage || 'AI summary unavailable — showing deterministic scan results.'}
            </div>
          )}

          {/* Overview Row */}
          <div className="grid grid-cols-1 md:grid-cols-3 gap-6">
            <GlassCard className="flex flex-col items-center justify-center gap-3">
              <RiskScoreGauge score={riskScore} />
              <div className="flex items-center gap-2">
                <span className="text-xs text-white/50">Verdict:</span>
                <Badge type={verdictMeta.badgeType}>{verdictMeta.label}</Badge>
              </div>
            </GlassCard>

            <GlassCard className="md:col-span-2 flex flex-col justify-between">
              <div>
                <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
                  <h3 className="text-lg font-semibold text-white">Scan Summary</h3>
                  <div className="flex items-center gap-2">
                    <span className={`px-2.5 py-1 rounded-lg border text-xs font-semibold ${verdictMeta.colorClass}`}>
                      {verdictMeta.label}
                    </span>
                    <button
                      type="button"
                      onClick={handleCopyReport}
                      className="btn-ghost text-xs py-1.5 px-3"
                    >
                      {copiedReport ? '✓ Copied report' : '📋 Copy report'}
                    </button>
                  </div>
                </div>

                <div className="grid grid-cols-2 sm:grid-cols-3 gap-3 mb-4">
                  <div className="p-3 rounded-xl bg-white/5 border border-white/5">
                    <div className="text-2xl font-bold text-red-400">{secretsCount}</div>
                    <div className="text-xs text-white/50">Secrets</div>
                  </div>
                  <div className="p-3 rounded-xl bg-white/5 border border-white/5">
                    <div className="text-2xl font-bold text-yellow-400">{patternsCount}</div>
                    <div className="text-xs text-white/50">Risky Patterns</div>
                  </div>
                  <div className="p-3 rounded-xl bg-white/5 border border-white/5 col-span-2 sm:col-span-1">
                    <div className="text-2xl font-bold text-orange-400">{dependenciesCount}</div>
                    <div className="text-xs text-white/50">Dependency CVEs</div>
                  </div>
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-3 text-xs text-white/40 pt-2 border-t border-white/5">
                <span>{report.filesScanned ?? 0} files scanned</span>
                <span>•</span>
                <span>{report.filesSkipped ?? 0} files skipped</span>
                {scanTimeLabel && (
                  <>
                    <span>•</span>
                    <span>Scan time: {scanTimeLabel}</span>
                  </>
                )}
                {report.aiProvider && (
                  <>
                    <span>•</span>
                    <span>AI: {report.aiProvider}</span>
                  </>
                )}
              </div>
            </GlassCard>
          </div>

          {/* AI Overview */}
          {aiOverview && (
            <GlassCard>
              <h3 className="text-lg font-semibold text-white mb-2">AI Security Overview</h3>
              <p className="text-sm text-white/75 leading-relaxed whitespace-pre-wrap">
                {aiOverview}
              </p>
              {Array.isArray(aiRisks) && aiRisks.length > 0 && (
                <ul className="mt-3 space-y-1 text-xs text-white/60 list-disc list-inside">
                  {aiRisks.map((risk, idx) => (
                    <li key={idx}>{risk}</li>
                  ))}
                </ul>
              )}
              {Array.isArray(aiSteps) && aiSteps.length > 0 && (
                <div className="mt-3 pt-3 border-t border-white/5">
                  <div className="text-xs font-semibold text-accent mb-1">Remediation Steps</div>
                  <ul className="space-y-1 text-xs text-white/60 list-disc list-inside">
                    {aiSteps.map((step, idx) => (
                      <li key={idx}>{step}</li>
                    ))}
                  </ul>
                </div>
              )}
            </GlassCard>
          )}

          {/* Findings List */}
          <GlassCard>
            <div className="flex flex-wrap items-center justify-between gap-4 mb-4">
              <h3 className="text-lg font-semibold text-white">
                Findings ({totalFindings})
              </h3>
            </div>

            {totalFindings === 0 ? (
              <EmptyState
                icon="✅"
                title="No issues found"
                message="No exposed secrets, risky code patterns, or vulnerable dependencies were detected in this PR."
              />
            ) : (
              <div className="space-y-6">
                {SEVERITY_ORDER.map((severity) => {
                  const items = groupedFindings[severity];
                  if (!items || items.length === 0) return null;
                  const meta = SEVERITY_META[severity];

                  return (
                    <div key={severity} className="space-y-3">
                      <div className="flex items-center gap-2">
                        <Badge type={meta.badgeType}>{meta.label}</Badge>
                        <span className="text-xs text-white/40">
                          {items.length} {items.length === 1 ? 'finding' : 'findings'}
                        </span>
                      </div>

                      {items.map((finding) => {
                        const location = finding.line ? `${finding.file}:${finding.line}` : finding.file;
                        const displayPreview =
                          finding.category === 'Secret'
                            ? formatMaskedPreview(finding.preview)
                            : finding.snippet || finding.preview;

                        return (
                          <div
                            key={finding.id}
                            className="p-4 bg-white/5 rounded-xl border border-white/10 space-y-2.5"
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <div className="flex flex-wrap items-center gap-2">
                                <Badge type={meta.badgeType}>{meta.label}</Badge>
                                <span className="px-2 py-0.5 rounded-md text-xs font-medium bg-white/10 text-white/80">
                                  {finding.category}
                                </span>
                                <span className="text-sm font-semibold text-white">{finding.title}</span>
                              </div>
                              <span className="text-xs font-mono text-white/50">{location}</span>
                            </div>

                            {finding.description && (
                              <p className="text-xs text-white/60">{finding.description}</p>
                            )}

                            {displayPreview && (
                              <div className="code-block text-xs text-white/80">
                                <code>{displayPreview}</code>
                              </div>
                            )}

                            {finding.category === 'Dependency' && (finding.cveIds.length > 0 || finding.fixedVersion) && (
                              <div className="flex flex-wrap items-center gap-2 text-xs">
                                {finding.cveIds.map((cve) => (
                                  <span
                                    key={cve}
                                    className="px-2 py-0.5 rounded bg-orange-500/15 border border-orange-500/30 text-orange-300 font-mono"
                                  >
                                    {cve}
                                  </span>
                                ))}
                                {finding.fixedVersion && (
                                  <span className="text-green-300 font-mono">
                                    Fixed in: {finding.fixedVersion}
                                  </span>
                                )}
                              </div>
                            )}

                            {finding.fixSuggestion && (
                              <div className="flex flex-wrap items-start justify-between gap-3 pt-2 border-t border-white/5">
                                <p className="text-xs text-white/75 flex-1">
                                  <span className="text-accent font-medium">Suggested fix: </span>
                                  {finding.fixSuggestion}
                                </p>
                                <button
                                  type="button"
                                  onClick={() => handleCopyFix(finding)}
                                  className="btn-ghost text-xs py-1 px-2.5 shrink-0"
                                >
                                  {copiedFindingId === finding.id ? '✓ Copied' : 'Copy fix'}
                                </button>
                              </div>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  );
                })}
              </div>
            )}
          </GlassCard>

          {/* Optional Post to GitHub section */}
          <GlassCard>
            <h3 className="text-base font-semibold text-white mb-2">Post Masked Report to GitHub</h3>
            <p className="text-xs text-white/50 mb-4">
              All secret matches remain masked before posting. Explicitly confirm below to enable posting a PR comment.
            </p>

            <label className="flex items-center gap-2.5 text-sm text-white/80 cursor-pointer select-none mb-4">
              <input
                type="checkbox"
                checked={allowPostToGithub}
                onChange={(e) => {
                  setAllowPostToGithub(e.target.checked);
                  if (actionMsg?.type === 'error') setActionMsg(null);
                }}
                className="accent-accent rounded focus:ring-2 focus:ring-accent focus:outline-none"
              />
              <span>Enable posting masked report to GitHub PR</span>
            </label>

            {actionMsg && (
              <p
                role="alert"
                className={`text-xs mb-3 ${actionMsg.type === 'success' ? 'text-green-400' : 'text-red-300'}`}
              >
                {actionMsg.text}
              </p>
            )}

            <button
              type="button"
              onClick={handlePostToGithub}
              disabled={!allowPostToGithub || posting}
              className="btn-ghost text-sm disabled:opacity-40 disabled:cursor-not-allowed"
            >
              {posting ? 'Posting...' : '📤 Post to GitHub'}
            </button>
          </GlassCard>
        </div>
      )}

      {loading && !report && (
        <GlassCard>
          <SkeletonLoader />
        </GlassCard>
      )}

      {!report && !loading && !error && (
        <EmptyState
          icon="🔐"
          title="Scan a pull request"
          message="Select a repository and PR number to check for exposed secrets, risky code patterns, and dependency vulnerabilities."
        />
      )}
    </PageShell>
  );
}
