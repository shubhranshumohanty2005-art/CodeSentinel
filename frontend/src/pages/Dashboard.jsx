// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useState, useEffect, useRef } from 'react';
import { Link } from 'react-router-dom';
import { motion } from 'framer-motion';
import ReactMarkdown from 'react-markdown';
import PageShell from '../components/layout/PageShell';
import GlassCard from '../components/layout/GlassCard';
import { RepoDropdownSkeleton } from '../components/shared/SkeletonLoader';
import ErrorNotice from '../components/shared/ErrorNotice';
import ConsentCheckbox from '../components/shared/ConsentCheckbox';
import { useAuth } from '../hooks/useAuth';
import { useRepos } from '../hooks/useRepos';
import { useAiConsent } from '../hooks/useAiConsent';
import { runHealthAgent, runBatchHealth, getBatchEstimate, getBatchRunStatus, cancelBatchRun } from '../api/client';
import { formatReviewedPRLabel, getFailedPRs, getFallbackNoticeText, getHealthCounts, isSummaryFallback } from '../utils/repoHealth';
import { isExternalHttpUrl, safeMarkdownUrlTransform } from '../utils/markdownSafety';
import { AI_CONSENT_VERSION } from '../utils/aiConsent';
import { ProgressBar } from '../components/shared/Loader';

const SAFE_MARKDOWN_COMPONENTS = {
  a: ({ href, children }) => {
    const safeHref = safeMarkdownUrlTransform(href);
    if (!safeHref) {
      return <span className="text-white/50 underline decoration-dotted">{children}</span>;
    }
    if (isExternalHttpUrl(safeHref)) {
      return (
        <a href={safeHref} target="_blank" rel="noopener noreferrer">
          {children}
        </a>
      );
    }
    return <a href={safeHref}>{children}</a>;
  },
  img: () => null,
};
import { markOnce } from '../utils/perf';
import { preloadRoute } from '../utils/routePreload';

// Persist the active batch run id so a page refresh can resume it.
const BATCH_RUN_STORAGE_KEY = 'cs_batch_run_id';

function persistBatchRun(runId) {
  try {
    if (runId) localStorage.setItem(BATCH_RUN_STORAGE_KEY, runId);
  } catch {
    // ignore storage errors
  }
}

function clearPersistedBatchRun() {
  try {
    localStorage.removeItem(BATCH_RUN_STORAGE_KEY);
  } catch {
    // ignore storage errors
  }
}

const tools = [
  { to: '/pr-review', icon: '🔍', title: 'PR Reviewer', description: 'Analyze pull requests for bugs, style, and security issues', color: '#00D4FF' },
  { to: '/security-scan', icon: '🔐', title: 'Security Scanner', description: 'Scan PRs for exposed secrets, risky patterns, and dependency CVEs', color: '#EF4444' },
  { to: '/dependency-health', icon: '📦', title: 'Dependency Health', description: 'Audit manifests for CVEs, outdated packages, and maintenance risks', color: '#06B6D4' },
  { to: '/coverage-gaps', icon: '🧪', title: 'PR Coverage Gaps', description: 'Detect changed functions in a PR that lack matching unit tests', color: '#EC4899' },
  { to: '/breaking-changes', icon: '⚠️', title: 'Breaking Changes', description: 'Catch removed exports, signature breaks, and API contract changes', color: '#F97316' },
  { to: '/docs', icon: '📝', title: 'Docs & Changelog', description: 'Generate README sections and changelog entries', color: '#8B5CF6' },
  { to: '/bug-triage', icon: '🐛', title: 'Bug Triage', description: 'Smart issue labeling, severity, and owner suggestion', color: '#F59E0B' },
  { to: '/test-scaffold', icon: '🧬', title: 'Test Generator', description: 'Scaffold unit tests in your existing framework', color: '#10B981' },
];

export default function Dashboard() {
  const { user, oauthScope, login } = useAuth();
  const { consented, consentRecord, setConsented } = useAiConsent();
  const consentRef = useRef(null);

  const { repos, loading: reposLoading, error: reposError, errorDetails: reposErrorDetails, fetchRepos } = useRepos();
  // Show all repos, connected ones first
  const sortedRepos = [...repos].sort((a, b) => (b.connected ? 1 : 0) - (a.connected ? 1 : 0));
  const [selectedRepo, setSelectedRepo] = useState('');

  useEffect(() => {
    if (!reposLoading && repos.length > 0) {
      markOnce('dashboard-repos-dropdown-render');
    }
  }, [reposLoading, repos.length]);

  const handleRunHealth = async ({ summaryOnly = false } = {}) => {
    const nextErrors = {};
    if (!selectedRepo) {
      nextErrors.repo = 'Please select a repository before running the Health Agent.';
    }
    if (!consented) {
      nextErrors.consent = 'Please tick the AI consent box before running the Health Agent.';
    }
    // Check if consent version is old for batch runs
    if (consentRecord && consentRecord.version !== AI_CONSENT_VERSION) {
      nextErrors.consent = 'Your AI consent version is outdated. Please re-consent to continue.';
    }
    if (Object.keys(nextErrors).length > 0) {
      setFieldErrors(nextErrors);
      if (nextErrors.consent && consentRef.current) {
        consentRef.current.focus();
        consentRef.current.scrollIntoView?.({ behavior: 'smooth', block: 'center' });
      }
      return;
    }

    setFieldErrors({});
    setHealthError(null);
    setLastSummaryOnly(summaryOnly);
    setHealthLoading(true);
    setSummaryRetrying(summaryOnly);
    setHealthProgress(summaryOnly ? 'Retrying summary...' : 'Starting health agent...');
    try {
      const res = await runHealthAgent(selectedRepo, {
        consent: consentRecord,
        summaryOnly,
        onProgress: (p) => setHealthProgress(`${p.message || p.status} (${p.percent || 0}%)`),
      });
      setHealthReport(res.data.report);
    } catch (e) {
      setHealthError(e);
    } finally {
      setHealthLoading(false);
      setSummaryRetrying(false);
      setHealthProgress(null);
    }
  };

  const handleRunBatchHealth = async () => {
    if (!selectedRepo) {
      setFieldErrors({ repo: 'Please select a repository before running the batch Health Agent.' });
      return;
    }
    if (!consented) {
      setFieldErrors({ consent: 'Please tick the AI consent box before running the batch Health Agent.' });
      return;
    }
    // Check if consent version is old
    if (consentRecord && consentRecord.version !== AI_CONSENT_VERSION) {
      setBatchConsentVersionOld(true);
      setFieldErrors({ consent: 'Your AI consent version is outdated. Please re-consent to run batch.' });
      return;
    }
    setBatchConsentVersionOld(false);
    setFieldErrors({});

    // Show the approved estimate (counts, cached, AI calls, batches, quota) before
    // confirming. The estimate endpoint makes NO AI calls.
    let estimateText = '';
    try {
      const estRes = await getBatchEstimate(selectedRepo);
      const d = estRes.data || {};
      estimateText = [
        '',
        '',
        `Estimate for ${selectedRepo}:`,
        `- ${d.openPRs} open PRs, ${d.openIssues} open issues`,
        `- ${d.cachedReviews} cached reviews (${d.uncachedPRs} PRs need AI)`,
        `- ~${d.aiCalls} AI calls across ${d.batches} batches (incl. summary)`,
        `- Remaining AI quota: ${d.remainingQuota}${d.quotaExhausted ? ' (exhausted - run will pause)' : ''}`,
      ].join('\n');
    } catch {
      estimateText = '';
    }

    const proceed = typeof window === 'undefined'
      ? true
      : window.confirm(
        'This will review ALL open PRs and issues for the selected repo.'
        + estimateText
        + '\n\nContinue?',
      );
    if (!proceed) return;

    setIsBatchMode(true);
    setBatchRepoCount(1);
    setBatchEstimatedTime(0);
    setBatchProgress(null);
    setBatchRunId(null);

    // Determine repos to process - use selected repo or all connected
    let reposToProcess = [];
    if (selectedRepo) {
      reposToProcess = [selectedRepo];
    } else {
      reposToProcess = sortedRepos.filter(r => r.connected).map(r => r.full_name);
    }

    if (reposToProcess.length === 0) {
      setIsBatchMode(false);
      setFieldErrors({ repo: 'No connected repositories available for batch processing.' });
      return;
    }

    // Generate a run ID
    const runId = `batch_${Date.now().toString(36)}`;
    setBatchRunId(runId);

    // Estimate time: ~10 seconds per repo as rough estimate
    const estimatedPerRepo = 10; // seconds
    const estimatedTime = reposToProcess.length * estimatedPerRepo;
    setBatchEstimatedTime(estimatedTime);

    setBatchProgress({ status: 'queued', percent: 0, message: `Starting batch on ${reposToProcess.length} repos...` });

    try {
      const res = await runBatchHealth(
        consentRecord?.uid || '',
        reposToProcess,
        {
          onProgress: (p) => {
            // p format: [run_id, uid, percent, status, message]
            const percent = p[2] || 0;
            const status = p[3] || 'running';
            const message = p[4] || '';
            setBatchProgress({ status, percent, message });
          },
          requireCurrentVersion: true,
        }
      );
      
      setBatchProgress(prev => prev ? { ...prev, status: res.status, percent: 100, message: `Batch complete (${res.completedRepos}/${res.totalRepos} repos)` } : null);
      setBatchRunId(res.runId || runId);
      persistBatchRun(res.runId || runId);
      
      // Auto-fetch status after a delay to show final status
      if (res.status === 'completed') {
        setTimeout(() => {
          fetchBatchStatus();
        }, 1000);
      }
    } catch (e) {
      setBatchProgress({ status: 'error', percent: batchProgress?.percent || 0, message: e.message || 'Batch failed' });
      setIsBatchMode(false);
    }
  };

  const fetchBatchStatus = async () => {
    if (!batchRunId) return;
    try {
      const res = await getBatchRunStatus(batchRunId);
      setBatchProgress(prev => prev ? { ...prev, status: res.status, percent: res.percent || 100, message: res.message || '' } : null);
      if (res.status === 'completed' || res.status === 'cancelled' || res.status === 'failed') {
        setIsBatchMode(false);
        setBatchRunId(null);
        clearPersistedBatchRun();
      }
    } catch (e) {
      console.error('Failed to fetch batch status:', e);
    }
  };

  const [healthLoading, setHealthLoading] = useState(false);
  const [summaryRetrying, setSummaryRetrying] = useState(false);
  const [healthProgress, setHealthProgress] = useState(null);
  const [healthReport, setHealthReport] = useState(null);
  const [healthError, setHealthError] = useState(null);
  const [lastSummaryOnly, setLastSummaryOnly] = useState(false);
  const [fieldErrors, setFieldErrors] = useState({});

  const [isBatchMode, setIsBatchMode] = useState(false);
  const [batchRepoCount, setBatchRepoCount] = useState(0);
  const [batchEstimatedTime, setBatchEstimatedTime] = useState(0);
  const [batchProgress, setBatchProgress] = useState(null);
  const [batchRunId, setBatchRunId] = useState(null);
  const [batchConsentVersionOld, setBatchConsentVersionOld] = useState(false);

  useEffect(() => {
    if (!reposLoading && repos.length > 0) {
      markOnce('dashboard-repos-dropdown-render');
    }
  }, [reposLoading, repos.length]);

  // Resume an in-flight batch run after a page refresh.
  useEffect(() => {
    let saved = null;
    try {
      saved = localStorage.getItem(BATCH_RUN_STORAGE_KEY);
    } catch {
      saved = null;
    }
    if (!saved) return;
    setBatchRunId(saved);
    setIsBatchMode(true);
    setBatchProgress({ status: 'running', percent: 0, message: 'Resuming previous batch run...' });
    getBatchRunStatus(saved)
      .then((res) => {
        setBatchProgress({
          status: res.status,
          percent: res.percent || 0,
          message: res.message || 'Resumed',
        });
        if (res.status === 'completed' || res.status === 'cancelled' || res.status === 'failed') {
          setIsBatchMode(false);
          setBatchRunId(null);
          clearPersistedBatchRun();
        }
      })
      .catch(() => {
        // Leave the run id in place so the user can retry or cancel manually.
      });
  }, []);

  const renderRepoControls = () => {
    if (reposLoading) {
      return <RepoDropdownSkeleton className="text-sm py-1.5 px-3 w-52" />;
    }
    if (reposErrorDetails || reposError) {
      return <ErrorNotice error={reposErrorDetails || reposError} onRetry={fetchRepos} compact />;
    }
    if (sortedRepos.length === 0) {
      return (
        <div className="flex flex-wrap items-center gap-3 text-xs">
          <span className="text-white/50">No accessible repositories found.</span>
          {oauthScope === 'public_repo' && (
            <button type="button" onClick={() => login('repo')} className="text-accent hover:underline">
              Include private repos
            </button>
          )}
          <Link to="/connect-repo" className="text-accent hover:underline">
            Connect repo &rarr;
          </Link>
        </div>
      );
    }
    return (
      <>
        <select
          value={selectedRepo}
          aria-invalid={Boolean(fieldErrors.repo)}
          onChange={(e) => {
            setSelectedRepo(e.target.value);
            if (fieldErrors.repo) setFieldErrors((p) => ({ ...p, repo: null }));
          }}
          className="glass-input text-sm py-1.5 px-3"
        >
          <option value="">Select a repo...</option>
          {sortedRepos.map(r => (
            <option key={r.id} value={r.full_name}>{r.full_name}</option>
          ))}
        </select>
        <button
          type="button"
          onClick={() => handleRunHealth()}
          disabled={healthLoading}
          className="btn-accent text-sm py-1.5 px-4 disabled:opacity-50"
        >
          {healthLoading && !summaryRetrying ? 'Running...' : 'Run Health Check'}
        </button>
      </>
    );
  };

  return (
    <PageShell
      title={user?.displayName ? `Welcome back, ${user.displayName}` : 'Welcome back'}
      subtitle="Your AI-powered code review dashboard"
    >
      {/* Tool cards */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-6 mb-12">
        {tools.map((tool, i) => (
          <motion.div
            key={tool.to}
            initial={{ opacity: 0, y: 20 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ delay: i * 0.1 }}
          >
            <Link
              to={tool.to}
              onMouseEnter={() => preloadRoute(tool.to)}
              onFocus={() => preloadRoute(tool.to)}
            >
              <GlassCard hover className="flex items-start gap-4">
                <div
                  className="w-14 h-14 rounded-xl flex items-center justify-center text-2xl flex-shrink-0"
                  style={{ background: `${tool.color}15`, border: `1px solid ${tool.color}30` }}
                >
                  {tool.icon}
                </div>
                <div>
                  <h3 className="text-lg font-semibold text-white mb-1">{tool.title}</h3>
                  <p className="text-sm text-white/50">{tool.description}</p>
                </div>
              </GlassCard>
            </Link>
          </motion.div>
        ))}
      </div>

      {/* Re-consent banner */}
      {batchConsentVersionOld && (
        <div className="mb-3 p-3 rounded-lg border border-red-400/30 bg-red-500/10 text-red-100 text-sm animate-shake">
          <span className="font-medium text-red-200">⚠️ </span>
          <span>Your AI consent version is outdated. Please re-consent to continue with batch operations.</span>
        </div>
      )}

      {/* Repo Health Agent card */}
      <motion.div
        initial={{ opacity: 0, y: 20 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ delay: 0.4 }}
      >
        <GlassCard className="mb-8">
          <div className="flex flex-wrap items-center justify-between gap-4 mb-4">
            <div>
              <h3 className="text-xl font-semibold text-white flex items-center gap-2">
                🤖 Repo Health Agent
              </h3>
              <p className="text-sm text-white/40 mt-1">
                Autonomous agent that reviews all open PRs and triages all issues
              </p>
            </div>
            <div className="flex gap-2 items-center">
              {renderRepoControls()}
            </div>
          </div>

          {/* Estimate card shown only in batch mode */}
          {isBatchMode && (
            <div className="mb-4 p-4 bg-navy-800 rounded-xl border border-white/5">
              <div className="grid grid-cols-2 gap-4">
                <div>
                  <div className="text-sm text-white/50">Estimated Duration</div>
                  <div className="text-3xl font-bold text-accent">{batchEstimatedTime}s</div>
                  <div className="text-xs text-white/40">approx. {batchEstimatedTime / 60}m {batchEstimatedTime % 60}s</div>
                </div>
                <div>
                  <div className="text-sm text-white/50">Repos</div>
                  <div className="text-3xl font-bold text-yellow-400">{batchRepoCount}</div>
                </div>
              </div>
            </div>
          )}

          {fieldErrors.repo && (
            <p role="alert" className="text-xs text-red-300 mb-3">{fieldErrors.repo}</p>
          )}

          <ConsentCheckbox
            className="mb-4"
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

          {batchProgress && (
            <div className="mb-3">
              <ProgressBar percent={batchProgress.percent} status={batchProgress.status} message={batchProgress.message} />
            </div>
          )}

          {healthProgress && (
            <div className="mb-3 text-xs text-accent animate-pulse">{healthProgress}</div>
          )}

          {!isBatchMode && (
            <div className="mb-4 flex flex-wrap items-center gap-3">
              <button
                type="button"
                onClick={handleRunBatchHealth}
                disabled={!selectedRepo || healthLoading}
                className="btn-ghost text-xs py-1.5 px-3 border border-accent/40 text-accent hover:bg-accent/10 disabled:opacity-50"
              >
                Review all PRs &amp; issues (batch)
              </button>
              {batchEstimatedTime > 0 && (
                <span className="text-xs text-white/50">
                  Estimated ~{batchEstimatedTime}s for {batchRepoCount} repo(s)
                </span>
              )}
            </div>
          )}

          {isBatchMode && (
            <div className="mb-4 flex gap-2">
              <button
                type="button"
                onClick={() => {
                  if (batchRunId) {
                    cancelBatchRun(batchRunId).then(() => {
                      setBatchProgress({ status: 'cancelled', percent: 100, message: 'Batch cancelled' });
                      setIsBatchMode(false);
                      setBatchRunId(null);
                      clearPersistedBatchRun();
                    });
                  }
                }}
                disabled={!batchRunId}
                className="btn-ghost text-xs py-1.5 px-3 border border-red-400/40 text-red-100 hover:bg-red-500/20 disabled:opacity-50"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={() => handleRunHealth()}
                disabled={healthLoading}
                className="btn-accent text-xs py-1.5 px-4 disabled:opacity-50"
              >
                {healthLoading && !summaryRetrying ? 'Running...' : 'Run Health Check'}
              </button>
              {isBatchMode && (
                <button
                  type="button"
                  onClick={() => handleRunHealth()}
                  disabled={healthLoading}
                  className="btn-ghost text-xs py-1.5 px-3 border border-gray-400 text-white/50 disabled:opacity-50"
                >
                  Run Single
                </button>
              )}
            </div>
          )}

          {healthError && (
            <div className="mb-4">
              <ErrorNotice
                error={healthError}
                onRetry={() => handleRunHealth({ summaryOnly: lastSummaryOnly })}
                compact
              />
            </div>
          )}

          {healthReport && (() => {
            const healthCounts = getHealthCounts(healthReport);
            const failedPRs = getFailedPRs(healthReport);
            const showFallbackNotice = isSummaryFallback(healthReport);
            return (
              <div className="mt-4 p-4 bg-white/5 rounded-xl">
                <div className="grid grid-cols-2 gap-4 mb-4">
                  <div className="text-center">
                    <div className="text-3xl font-bold text-accent">{healthCounts.reviewed}</div>
                    <div className="text-xs text-white/40">{formatReviewedPRLabel(healthCounts)}</div>
                    {healthCounts.selectionNote && (
                      <div className="text-[11px] text-white/45 mt-0.5">
                        {healthCounts.selectionNote}
                      </div>
                    )}
                    {healthCounts.cached > 0 && (
                      <div className="text-[11px] text-white/40 mt-0.5">
                        {healthCounts.cached} from cache
                      </div>
                    )}
                  </div>
                  <div className="text-center">
                    <div className="text-3xl font-bold text-yellow-400">
                      {healthCounts.issues}{healthCounts.issuesTruncated ? '+' : ''}
                    </div>
                    <div className="text-xs text-white/40">Open Issues</div>
                  </div>
                </div>

                {healthCounts.failed > 0 && (
                  <div
                    role="status"
                    className="mb-4 p-3 rounded-lg border border-amber-400/30 bg-amber-500/10 text-amber-100 text-xs"
                  >
                    <div className="font-medium text-amber-200 mb-1">
                      {healthCounts.failed} PR {healthCounts.failed === 1 ? 'review' : 'reviews'} failed
                    </div>
                    {failedPRs.length > 0 && (
                      <ul className="space-y-1 text-amber-100/85 list-disc list-inside">
                        {failedPRs.map((pr, idx) => {
                          const reason = pr?.error || pr?.reason || '';
                          return (
                            <li key={pr?.number ?? idx}>
                              <span className="font-medium">#{pr?.number ?? '?'}</span>
                              {pr?.title ? ` ${pr.title}` : ''}
                              {reason ? ` — ${reason}` : ''}
                            </li>
                          );
                        })}
                      </ul>
                    )}
                  </div>
                )}

                {showFallbackNotice && (
                  <div
                    role="status"
                    className="mb-4 p-3 rounded-lg border border-amber-400/30 bg-amber-500/10 flex flex-wrap items-center justify-between gap-3"
                  >
                    <div className="text-xs text-amber-100/90 flex-1 min-w-[200px]">
                      <span className="font-medium text-amber-200">Fallback summary: </span>
                      {getFallbackNoticeText(healthReport)}
                    </div>
                    <button
                      type="button"
                      onClick={() => handleRunHealth({ summaryOnly: true })}
                      disabled={healthLoading}
                      className="btn-ghost text-xs py-1.5 px-3 border border-amber-400/40 text-amber-100 hover:bg-amber-500/20 disabled:opacity-50 whitespace-nowrap"
                    >
                      {summaryRetrying ? 'Retrying...' : 'Retry summary'}
                    </button>
                  </div>
                )}

                <div className="text-sm text-white/75 prose prose-invert prose-sm max-w-none
                                prose-headings:text-white prose-headings:font-semibold prose-headings:mt-3 prose-headings:mb-1.5
                                prose-p:my-1.5 prose-ul:my-1.5 prose-ol:my-1.5 prose-li:my-0.5
                                prose-code:text-accent prose-code:bg-white/10 prose-code:px-1 prose-code:py-0.5 prose-code:rounded
                                prose-a:text-accent prose-a:no-underline hover:prose-a:underline">
                  <ReactMarkdown
                    urlTransform={safeMarkdownUrlTransform}
                    components={SAFE_MARKDOWN_COMPONENTS}
                  >
                    {healthReport.healthSummary || ''}
                  </ReactMarkdown>
                </div>
              </div>
            );
          })()}
        </GlassCard>
      </motion.div>

      {/* Quick links */}
      <div className="flex gap-4">
        <Link
          to="/connect-repo"
          onMouseEnter={() => preloadRoute('/connect-repo')}
          onFocus={() => preloadRoute('/connect-repo')}
          className="btn-ghost text-sm"
        >
          📁 Manage Repositories
        </Link>
        <Link
          to="/settings"
          onMouseEnter={() => preloadRoute('/settings')}
          onFocus={() => preloadRoute('/settings')}
          className="btn-ghost text-sm"
        >
          ⚙️ Settings
        </Link>
      </div>
    </PageShell>
  );
}