// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useState, useRef, useMemo } from 'react';
import PageShell from '../components/layout/PageShell';
import GlassCard from '../components/layout/GlassCard';
import { ProgressBar } from '../components/shared/Loader';
import Badge from '../components/shared/Badge';
import EmptyState from '../components/shared/EmptyState';
import SkeletonLoader from '../components/shared/SkeletonLoader';
import RepoSelect from '../components/shared/RepoSelect';
import ErrorNotice from '../components/shared/ErrorNotice';
import ConsentCheckbox from '../components/shared/ConsentCheckbox';
import { runBreakingChanges } from '../api/client';
import { useJobStatus } from '../hooks/useJobStatus';
import { useRepos } from '../hooks/useRepos';
import { useAiConsent } from '../hooks/useAiConsent';
import { validatePositiveNumberInput } from '../utils/aiConsent';
import {
  getBreakingVerdictMeta,
  getBreakingSeverityMeta,
  sortBreakingFindings,
  buildBreakingChangeMarkdown,
  maskSensitiveSnippet,
} from '../utils/featureHelpers';

async function copyToClipboard(text) {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return true;
  }
  return false;
}

export default function BreakingChanges() {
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
  const [copyMsg, setCopyMsg] = useState(null);

  const repoId = repo.replace('/', '_');
  const rtdbStatus = useJobStatus(repoId, jobId, loading && !streamStatus);
  const jobStatus = streamStatus || rtdbStatus;

  const findings = useMemo(
    () => sortBreakingFindings(report?.findings || report?.changes || report?.breakingChanges || []),
    [report?.findings, report?.changes, report?.breakingChanges]
  );

  const verdictMeta = useMemo(
    () => getBreakingVerdictMeta(report?.verdict),
    [report?.verdict]
  );

  const counts = useMemo(() => {
    const c = report?.counts || {};
    return {
      breaking: c.breaking ?? findings.filter((f) => getBreakingSeverityMeta(f.severity).key === 'breaking').length,
      risky: c.risky ?? findings.filter((f) => getBreakingSeverityMeta(f.severity).key === 'risky').length,
      info: c.info ?? findings.filter((f) => getBreakingSeverityMeta(f.severity).key === 'info').length,
    };
  }, [report?.counts, findings]);

  const migrationNotes = report?.aiSummary?.migrationNotes || report?.aiSummary?.overview || report?.migrationNotes || '';
  const migrationSteps = Array.isArray(report?.aiSummary?.migrationSteps) ? report.aiSummary.migrationSteps : [];
  const semverBump = report?.aiSummary?.semverBump || report?.aiSummary?.recommendedBump || report?.semverBump || '';

  const handleDetect = async ({ isRetry = false } = {}) => {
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
      nextErrors.consent = 'Please tick the AI consent box before generating AI migration notes.';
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
    setCopyMsg(null);
    setCopiedReport(false);
    setReport(null);
    setStreamStatus({ status: 'queued', percent: 5, message: 'Inspecting PR diff for breaking API changes...' });

    try {
      const res = await runBreakingChanges(repo, parsedPr, {
        includeAi,
        consent: includeAi ? consentRecord : null,
        refreshToken: isRetry,
        onProgress: (p) => setStreamStatus((prev) => ({ ...(prev || {}), ...p })),
      });
      setReport(res.data.report || res.data);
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
    const markdown = buildBreakingChangeMarkdown(report, targetRepo, targetPr);
    try {
      const copied = await copyToClipboard(markdown);
      if (copied) {
        setCopiedReport(true);
        setTimeout(() => setCopiedReport(false), 2500);
      } else {
        setCopyMsg('Clipboard access is unavailable in this browser.');
      }
    } catch {
      setCopyMsg('Failed to copy report to clipboard.');
    }
  };

  const getSemverBadgeType = (bump) => {
    const b = String(bump || '').toLowerCase();
    if (b === 'major') return 'critical';
    if (b === 'minor') return 'warning';
    return 'info';
  };

  return (
    <PageShell
      title="⚠️ Breaking Change Detector"
      subtitle="Detect removed exports, narrowed signatures, and API contract changes in pull requests"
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
              perfMarkName="breaking-changes-repos-dropdown-render"
            />
            {fieldErrors.repo && (
              <p role="alert" className="text-xs text-red-300 mt-1.5">{fieldErrors.repo}</p>
            )}
          </div>
          <div>
            <label htmlFor="breaking-pr-number-input" className="text-xs text-white/40 mb-1 block">
              PR Number
            </label>
            <input
              id="breaking-pr-number-input"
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
          <span>Include AI migration notes &amp; semver bump</span>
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
            AI migration notes disabled — running deterministic signature and export diff checks only.
          </p>
        )}

        <button
          type="button"
          onClick={() => handleDetect({ isRetry: false })}
          disabled={loading}
          className="btn-accent mt-4 disabled:opacity-50"
        >
          {loading ? 'Analyzing...' : 'Detect Breaking Changes'}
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
          <ErrorNotice error={error} onRetry={() => handleDetect({ isRetry: true })} />
        </div>
      )}

      {/* Results */}
      {report && (
        <div className="space-y-6">
          {report.partial && (
            <div
              role="status"
              className="p-4 rounded-xl border border-amber-400/30 bg-amber-500/10 text-amber-200 text-sm"
            >
              <strong className="font-semibold">Partial breaking-change scan</strong> —{' '}
              {report.partialMessage || 'Scan results are partial to stay within free-tier limits.'}
            </div>
          )}
          {report.aiStatus === 'unavailable' && (
            <div
              role="status"
              className="p-4 rounded-xl border border-blue-400/30 bg-blue-500/10 text-blue-200 text-sm"
            >
              {report.aiMessage || 'AI migration notes unavailable — showing deterministic breaking-change results.'}
            </div>
          )}

          {/* Overview Row */}
          <GlassCard>
            <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
              <div className="flex flex-wrap items-center gap-3">
                <h3 className="text-lg font-semibold text-white">Compatibility Verdict</h3>
                <span className={`px-3 py-1 rounded-lg border text-xs font-semibold ${verdictMeta.colorClass}`}>
                  {verdictMeta.label}
                </span>
              </div>
              <button
                type="button"
                onClick={handleCopyReport}
                className="btn-ghost text-xs py-1.5 px-3"
              >
                {copiedReport ? '✓ Copied report' : '📋 Copy report'}
              </button>
            </div>

            {copyMsg && (
              <p role="alert" className="text-xs text-red-300 mb-3">{copyMsg}</p>
            )}

            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 mb-4">
              <div className="p-3 rounded-xl bg-white/5 border border-white/5">
                <div className="text-2xl font-bold text-red-400">{counts.breaking}</div>
                <div className="text-xs text-white/50">Breaking</div>
              </div>
              <div className="p-3 rounded-xl bg-white/5 border border-white/5">
                <div className="text-2xl font-bold text-yellow-400">{counts.risky}</div>
                <div className="text-xs text-white/50">Risky</div>
              </div>
              <div className="p-3 rounded-xl bg-white/5 border border-white/5">
                <div className="text-2xl font-bold text-blue-400">{counts.info}</div>
                <div className="text-xs text-white/50">Info</div>
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-3 text-xs text-white/40 pt-2 border-t border-white/5">
              <span>PR #{scannedTarget.prNumber || prNumber}</span>
              {report.aiProvider && (
                <>
                  <span>•</span>
                  <span>AI: {report.aiProvider}</span>
                </>
              )}
            </div>
          </GlassCard>

          {/* Optional AI Migration Notes & Semver Bump */}
          {(migrationNotes || migrationSteps.length > 0 || semverBump) && (
            <GlassCard>
              <div className="flex flex-wrap items-center justify-between gap-3 mb-3">
                <h3 className="text-lg font-semibold text-white">AI Migration Notes</h3>
                {semverBump && (
                  <div className="flex items-center gap-2">
                    <span className="text-xs text-white/50">Recommended Semver Bump:</span>
                    <Badge type={getSemverBadgeType(semverBump)}>{semverBump}</Badge>
                  </div>
                )}
              </div>
              {migrationNotes && (
                <p className="text-sm text-white/75 leading-relaxed whitespace-pre-wrap">
                  {maskSensitiveSnippet(migrationNotes)}
                </p>
              )}
              {migrationSteps.length > 0 && (
                <ul className="mt-3 space-y-1 text-xs text-white/70 list-disc list-inside">
                  {migrationSteps.map((step, i) => (
                    <li key={i}>{maskSensitiveSnippet(step)}</li>
                  ))}
                </ul>
              )}
            </GlassCard>
          )}

          {/* Findings List */}
          <GlassCard>
            <h3 className="text-lg font-semibold text-white mb-4">
              Findings ({findings.length})
            </h3>

            {findings.length === 0 ? (
              <EmptyState
                icon="✅"
                title="No breaking changes detected"
                message="No removed symbols, incompatible signature changes, or breaking API diffs were found in this PR."
              />
            ) : (
              <div className="space-y-4">
                {findings.map((finding, idx) => {
                  const sevMeta = getBreakingSeverityMeta(finding.severity);
                  const location = finding.line ? `${finding.file}:${finding.line}` : finding.file || 'unknown';
                  const before = maskSensitiveSnippet(finding.beforeSnippet || finding.before);
                  const after = maskSensitiveSnippet(finding.afterSnippet || finding.after);

                  return (
                    <div
                      key={finding.id || `${finding.file}-${finding.line || idx}`}
                      className="p-4 bg-white/5 rounded-xl border border-white/10 space-y-3"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-2">
                          <Badge type={sevMeta.badgeType}>{sevMeta.label}</Badge>
                          <span className="text-sm font-semibold text-white">
                            {maskSensitiveSnippet(finding.title || finding.symbol || finding.kind || 'API Change')}
                          </span>
                          {finding.stillReferenced !== undefined && finding.stillReferenced !== null && (
                            <span
                              className={`px-2 py-0.5 rounded text-xs border ${
                                finding.stillReferenced
                                  ? 'bg-red-500/15 border-red-500/30 text-red-300'
                                  : 'bg-white/10 border-white/10 text-white/60'
                              }`}
                            >
                              {finding.stillReferenced ? 'Still referenced in repo' : 'No repo callers found'}
                            </span>
                          )}
                        </div>
                        <span className="text-xs font-mono text-white/50">{location}</span>
                      </div>

                      {(finding.affected || finding.affectedFiles) && (
                        <div className="text-xs text-white/70">
                          <span className="text-white/40">Affected: </span>
                          <code className="font-mono text-accent">
                            {maskSensitiveSnippet(
                              Array.isArray(finding.affected ?? finding.affectedFiles)
                                ? (finding.affected ?? finding.affectedFiles).join(', ')
                                : (finding.affected ?? finding.affectedFiles)
                            )}
                          </code>
                        </div>
                      )}

                      {(before || after) && (
                        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                          {before && (
                            <div className="code-block text-xs text-red-200/90 border-red-500/20">
                              <div className="text-[11px] uppercase tracking-wider text-red-300/70 mb-1">Before</div>
                              <pre className="whitespace-pre-wrap">{before}</pre>
                            </div>
                          )}
                          {after && (
                            <div className="code-block text-xs text-green-200/90 border-green-500/20">
                              <div className="text-[11px] uppercase tracking-wider text-green-300/70 mb-1">After</div>
                              <pre className="whitespace-pre-wrap">{after}</pre>
                            </div>
                          )}
                        </div>
                      )}

                      {finding.migrationNote && (
                        <p className="text-xs text-white/75 pt-2 border-t border-white/5">
                          <span className="text-accent font-medium">Migration note: </span>
                          {maskSensitiveSnippet(finding.migrationNote)}
                        </p>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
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
          icon="⚠️"
          title="Check for breaking changes"
          message="Select a repository and PR number to analyze public API signatures, exports, and compatibility."
        />
      )}
    </PageShell>
  );
}
