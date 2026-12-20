// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useState, useRef, useMemo } from 'react';
import { Link } from 'react-router-dom';
import PageShell from '../components/layout/PageShell';
import GlassCard from '../components/layout/GlassCard';
import { ProgressBar } from '../components/shared/Loader';
import Badge from '../components/shared/Badge';
import EmptyState from '../components/shared/EmptyState';
import SkeletonLoader from '../components/shared/SkeletonLoader';
import RepoSelect from '../components/shared/RepoSelect';
import ErrorNotice from '../components/shared/ErrorNotice';
import ConsentCheckbox from '../components/shared/ConsentCheckbox';
import { runCoverageGaps } from '../api/client';
import { useJobStatus } from '../hooks/useJobStatus';
import { useRepos } from '../hooks/useRepos';
import { useAiConsent } from '../hooks/useAiConsent';
import { validatePositiveNumberInput } from '../utils/aiConsent';
import {
  normalizeCoverageStatus,
  getCoverageStatusMeta,
  sortCoverageFunctions,
  buildCoverageGapMarkdown,
  maskSensitiveSnippet,
} from '../utils/featureHelpers';

async function copyToClipboard(text) {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return true;
  }
  return false;
}

function GapScoreGauge({ gapScore = 0 }) {
  const clamped = Math.max(0, Math.min(100, Number.isFinite(Number(gapScore)) ? Number(gapScore) : 0));
  const getColor = (s) => {
    if (s <= 20) return '#22C55E';
    if (s <= 50) return '#EAB308';
    if (s <= 75) return '#F97316';
    return '#EF4444';
  };
  const color = getColor(clamped);
  const circumference = 2 * Math.PI * 54;
  const offset = circumference - (clamped / 100) * circumference;

  return (
    <div className="flex flex-col items-center gap-2">
      <div className="relative w-32 h-32">
        <svg className="w-32 h-32 -rotate-90" viewBox="0 0 120 120">
          <circle
            cx="60"
            cy="60"
            r="54"
            fill="none"
            stroke="rgba(255,255,255,0.05)"
            strokeWidth="8"
          />
          <circle
            cx="60"
            cy="60"
            r="54"
            fill="none"
            stroke={color}
            strokeWidth="8"
            strokeLinecap="round"
            strokeDasharray={circumference}
            strokeDashoffset={offset}
            style={{ transition: 'stroke-dashoffset 1s ease-out' }}
          />
        </svg>
        <div className="absolute inset-0 flex flex-col items-center justify-center">
          <span className="text-3xl font-bold" style={{ color }}>{clamped}%</span>
          <span className="text-xs text-white/40">uncovered</span>
        </div>
      </div>
      <span className="text-sm font-medium" style={{ color }}>Gap Score</span>
    </div>
  );
}

export default function CoverageGaps() {
  const { repos, loading: reposLoading, error: reposError, errorDetails: reposErrorDetails, fetchRepos } = useRepos();
  const { consented, consentRecord, setConsented } = useAiConsent();
  const consentRef = useRef(null);

  const [repo, setRepo] = useState('');
  const [prNumber, setPrNumber] = useState('');
  const [includeAi, setIncludeAi] = useState(true);
  const [filterMode, setFilterMode] = useState('all');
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

  const allFunctions = useMemo(
    () => sortCoverageFunctions(report?.functions || report?.gaps || report?.items || report?.findings || report?.symbols || []),
    [report?.functions, report?.gaps, report?.items, report?.findings, report?.symbols]
  );

  const visibleFunctions = useMemo(() => {
    if (filterMode === 'uncovered') {
      return allFunctions.filter((fn) => normalizeCoverageStatus(fn.status) !== 'covered');
    }
    return allFunctions;
  }, [allFunctions, filterMode]);

  const counts = useMemo(() => {
    const c = report?.counts || {};
    return {
      totalChanged: c.totalChanged ?? c.total ?? allFunctions.length,
      covered: c.covered ?? allFunctions.filter((f) => normalizeCoverageStatus(f.status) === 'covered').length,
      possiblyCovered:
        c.possiblyCovered ?? allFunctions.filter((f) => normalizeCoverageStatus(f.status) === 'possibly_covered').length,
      uncovered: c.uncovered ?? allFunctions.filter((f) => normalizeCoverageStatus(f.status) === 'uncovered').length,
    };
  }, [report?.counts, allFunctions]);

  const gapScore = Number.isFinite(Number(report?.gapScore ?? report?.uncoveredPercent))
    ? Number(report?.gapScore ?? report?.uncoveredPercent)
    : counts.totalChanged > 0
      ? Math.round((counts.uncovered / counts.totalChanged) * 100)
      : 0;

  const handleAnalyze = async ({ isRetry = false } = {}) => {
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
      nextErrors.consent = 'Please tick the AI consent box before requesting AI test outline suggestions.';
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
    setStreamStatus({ status: 'queued', percent: 5, message: 'Analyzing PR diff for test coverage gaps...' });

    try {
      const res = await runCoverageGaps(repo, parsedPr, {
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
    const markdown = buildCoverageGapMarkdown(report, targetRepo, targetPr);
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

  const buildScaffoldUrl = (fn) => {
    const params = new URLSearchParams();
    const targetRepo = scannedTarget.repo || repo;
    if (targetRepo) params.set('repo', targetRepo);
    if (fn?.file) params.set('file', fn.file);
    const fnName = fn?.name || fn?.functionName || fn?.function || fn?.symbol || '';
    if (fnName) params.set('function', fnName);
    return `/test-scaffold?${params.toString()}`;
  };

  return (
    <PageShell
      title="🧪 PR Test Coverage Gaps"
      subtitle="Spot newly added or modified functions without matching unit tests in your PR (static heuristic analysis)"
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
              perfMarkName="coverage-gaps-repos-dropdown-render"
            />
            {fieldErrors.repo && (
              <p role="alert" className="text-xs text-red-300 mt-1.5">{fieldErrors.repo}</p>
            )}
          </div>
          <div>
            <label htmlFor="coverage-pr-number-input" className="text-xs text-white/40 mb-1 block">
              PR Number
            </label>
            <input
              id="coverage-pr-number-input"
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
          <span>Include AI test outline suggestions</span>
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
            AI test outlines disabled — running deterministic changed-function and test-file matching only.
          </p>
        )}

        <button
          type="button"
          onClick={() => handleAnalyze({ isRetry: false })}
          disabled={loading}
          className="btn-accent mt-4 disabled:opacity-50"
        >
          {loading ? 'Analyzing...' : 'Find Coverage Gaps'}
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
          <ErrorNotice error={error} onRetry={() => handleAnalyze({ isRetry: true })} />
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
              <strong className="font-semibold">Partial coverage analysis</strong> —{' '}
              {report.partialMessage || 'Scan results are partial to stay within free-tier limits.'}
            </div>
          )}
          {report.aiStatus === 'unavailable' && (
            <div
              role="status"
              className="p-4 rounded-xl border border-blue-400/30 bg-blue-500/10 text-blue-200 text-sm"
            >
              {report.aiMessage || 'AI test outline suggestions unavailable — showing deterministic coverage gap analysis.'}
            </div>
          )}

          {/* Overview Row */}
          <div className="grid grid-cols-1 md:grid-cols-3 gap-6">
            <GlassCard className="flex flex-col items-center justify-center gap-2">
              <GapScoreGauge gapScore={gapScore} />
            </GlassCard>

            <GlassCard className="md:col-span-2 flex flex-col justify-between">
              <div>
                <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
                  <h3 className="text-lg font-semibold text-white">Coverage Gap Summary</h3>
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

                <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 mb-4">
                  <div className="p-3 rounded-xl bg-white/5 border border-white/5">
                    <div className="text-2xl font-bold text-white">{counts.totalChanged}</div>
                    <div className="text-xs text-white/50">Total Changed</div>
                  </div>
                  <div className="p-3 rounded-xl bg-white/5 border border-white/5">
                    <div className="text-2xl font-bold text-green-400">{counts.covered}</div>
                    <div className="text-xs text-white/50">Covered</div>
                  </div>
                  <div className="p-3 rounded-xl bg-white/5 border border-white/5">
                    <div className="text-2xl font-bold text-yellow-400">{counts.possiblyCovered}</div>
                    <div className="text-xs text-white/50">Possibly Covered</div>
                  </div>
                  <div className="p-3 rounded-xl bg-white/5 border border-white/5">
                    <div className="text-2xl font-bold text-red-400">{counts.uncovered}</div>
                    <div className="text-xs text-white/50">Uncovered</div>
                  </div>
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
          </div>

          {/* Changed Functions List */}
          <GlassCard>
            <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
              <h3 className="text-lg font-semibold text-white">
                Changed Functions ({visibleFunctions.length})
              </h3>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setFilterMode('all')}
                  className={`px-3 py-1.5 rounded-lg text-xs font-medium transition-colors ${
                    filterMode === 'all'
                      ? 'bg-accent/15 text-accent border border-accent/30'
                      : 'bg-white/5 text-white/60 hover:text-white'
                  }`}
                >
                  All ({allFunctions.length})
                </button>
                <button
                  type="button"
                  onClick={() => setFilterMode('uncovered')}
                  className={`px-3 py-1.5 rounded-lg text-xs font-medium transition-colors ${
                    filterMode === 'uncovered'
                      ? 'bg-accent/15 text-accent border border-accent/30'
                      : 'bg-white/5 text-white/60 hover:text-white'
                  }`}
                >
                  Uncovered / Partial ({counts.uncovered + counts.possiblyCovered})
                </button>
              </div>
            </div>

            {visibleFunctions.length === 0 ? (
              <EmptyState
                icon="✅"
                title={allFunctions.length === 0 ? 'No changed functions found' : 'No uncovered functions'}
                message={
                  allFunctions.length === 0
                    ? 'No newly added or modified functions were detected in this PR diff.'
                    : 'All changed functions appear to have matching test references.'
                }
              />
            ) : (
              <div className="space-y-3">
                {visibleFunctions.map((fn, idx) => {
                  const statusMeta = getCoverageStatusMeta(fn.status);
                  const fnName = fn.name || fn.functionName || fn.function || fn.symbol || 'anonymous';
                  const location = fn.line ? `${fn.file}:${fn.line}` : fn.file || 'unknown';
                  const outline = fn.aiTestOutline || fn.suggestedTestOutline || fn.testOutline || fn.suggestedOutline;

                  return (
                    <div
                      key={`${fn.file}-${fnName}-${fn.line || idx}`}
                      className="p-4 bg-white/5 rounded-xl border border-white/10 space-y-2.5"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-3">
                        <div className="flex flex-wrap items-center gap-2">
                          <Badge type={statusMeta.badgeType}>{statusMeta.label}</Badge>
                          <span className="text-sm font-mono font-semibold text-white">
                            {maskSensitiveSnippet(fnName)}
                          </span>
                          <span className="text-xs font-mono text-white/50">{location}</span>
                        </div>

                        <Link
                          to={buildScaffoldUrl(fn)}
                          className="btn-ghost text-xs py-1.5 px-3"
                        >
                          🧪 Generate tests
                        </Link>
                      </div>

                      {fn.riskHint && (
                        <p className="text-xs text-white/65">
                          <span className="text-amber-300 font-medium">Risk hint: </span>
                          {maskSensitiveSnippet(fn.riskHint)}
                        </p>
                      )}

                      {outline && (
                        <div className="code-block text-xs text-white/80">
                          <div className="text-accent font-sans font-medium mb-1">Suggested test outline</div>
                          <pre className="whitespace-pre-wrap">{maskSensitiveSnippet(outline)}</pre>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}

            <p className="mt-5 pt-3 border-t border-white/5 text-xs text-white/40">
              Heuristic notice: Coverage status is inferred statically by matching changed function names against
              modified or repository test files. Indirect integration tests or dynamically invoked handlers may still
              appear as Uncovered or Possibly covered.
            </p>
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
          icon="🧪"
          title="Find test coverage gaps"
          message="Select a repository and PR number to detect changed functions missing test coverage."
        />
      )}
    </PageShell>
  );
}
