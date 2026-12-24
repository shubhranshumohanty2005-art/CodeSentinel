// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useState, useEffect, useRef, useCallback } from 'react';
import { Link } from 'react-router-dom';
import { motion } from 'framer-motion';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import PageShell from '../components/layout/PageShell';
import GlassCard from '../components/layout/GlassCard';
import { RepoDropdownSkeleton } from '../components/shared/SkeletonLoader';
import ErrorNotice from '../components/shared/ErrorNotice';
import ConsentCheckbox from '../components/shared/ConsentCheckbox';
import { useAuth } from '../hooks/useAuth';
import { useRepos } from '../hooks/useRepos';
import { useAiConsent } from '../hooks/useAiConsent';
import {
  runHealthAgent,
  runBatchHealth,
  getBatchEstimate,
  getBatchRunStatus,
  cancelBatchRun,
} from '../api/client';
import {
  formatReviewedPRLabel,
  getFailedPRs,
  getFallbackNoticeText,
  getHealthCounts,
  isSummaryFallback,
} from '../utils/repoHealth';
import { isExternalHttpUrl, safeMarkdownUrlTransform, stripMarkdownFence, fixHeadingSpacing } from '../utils/markdownSafety';
import { AI_CONSENT_VERSION } from '../utils/aiConsent';
import { ProgressBar } from '../components/shared/Loader';
import { markOnce } from '../utils/perf';
import { preloadRoute } from '../utils/routePreload';

const SAFE_MARKDOWN_COMPONENTS = {
  h1: ({ children }) => <h1 className="text-lg font-bold text-white mt-3 mb-1.5">{children}</h1>,
  h2: ({ children }) => <h2 className="text-base font-semibold text-white mt-3 mb-1.5">{children}</h2>,
  h3: ({ children }) => <h3 className="text-sm font-semibold text-white mt-3 mb-1">{children}</h3>,
  h4: ({ children }) => <h4 className="text-sm font-medium text-white/90 mt-2 mb-1">{children}</h4>,
  p: ({ children }) => <p className="my-1.5 leading-relaxed">{children}</p>,
  strong: ({ children }) => <strong className="font-semibold text-white">{children}</strong>,
  ul: ({ children }) => <ul className="list-disc list-inside my-1.5 space-y-0.5">{children}</ul>,
  ol: ({ children }) => <ol className="list-decimal list-inside my-1.5 space-y-0.5">{children}</ol>,
  li: ({ children }) => <li className="text-white/80">{children}</li>,
  code: ({ children }) => (
    <code className="text-accent bg-white/10 px-1 py-0.5 rounded font-mono text-xs">{children}</code>
  ),
  pre: ({ children }) => (
    <pre className="bg-navy-900/80 border border-white/10 rounded-lg p-3 overflow-x-auto my-2 text-xs">
      {children}
    </pre>
  ),
  blockquote: ({ children }) => (
    <blockquote className="border-l-2 border-accent/50 pl-3 my-2 text-white/65 italic">{children}</blockquote>
  ),
  a: ({ href, children }) => {
    const safeHref = safeMarkdownUrlTransform(href);
    if (!safeHref) {
      return <span className="text-white/50 underline decoration-dotted">{children}</span>;
    }
    if (isExternalHttpUrl(safeHref)) {
      return (
        <a href={safeHref} target="_blank" rel="noopener noreferrer" className="text-accent hover:underline">
          {children}
        </a>
      );
    }
    return <a href={safeHref} className="text-accent hover:underline">{children}</a>;
  },
  img: () => null,
};

// Persist the active batch run so a page refresh or second tab can resume it.
const BATCH_RUN_STORAGE_KEY = 'cs_batch_run_id';
const MAX_AUTO_429_RETRIES = 3;

function readPersistedBatchRun() {
  try {
    const raw = localStorage.getItem(BATCH_RUN_STORAGE_KEY);
    if (!raw) return null;
    if (raw.startsWith('{')) {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed.runId === 'string' && parsed.runId) {
        return { runId: parsed.runId, repo: typeof parsed.repo === 'string' ? parsed.repo : '' };
      }
      return null;
    }
    return { runId: raw, repo: '' };
  } catch {
    return null;
  }
}

function persistBatchRun(runId, repo) {
  try {
    if (runId) {
      localStorage.setItem(BATCH_RUN_STORAGE_KEY, JSON.stringify({ runId, repo: repo || '' }));
    }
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
  const cancelRequestedRef = useRef(false);
  const mountedRef = useRef(true);
  const batchBusyRef = useRef(false);

  const { repos, loading: reposLoading, error: reposError, errorDetails: reposErrorDetails, fetchRepos } = useRepos();
  const sortedRepos = [...repos].sort((a, b) => (b.connected ? 1 : 0) - (a.connected ? 1 : 0));
  const [selectedRepo, setSelectedRepo] = useState('');

  const [healthLoading, setHealthLoading] = useState(false);
  const [summaryRetrying, setSummaryRetrying] = useState(false);
  const [healthProgress, setHealthProgress] = useState(null);
  const [healthReport, setHealthReport] = useState(null);
  const [healthError, setHealthError] = useState(null);
  const [lastSummaryOnly, setLastSummaryOnly] = useState(false);
  const [fieldErrors, setFieldErrors] = useState({});

  const [estimateLoading, setEstimateLoading] = useState(false);
  const [batchEstimate, setBatchEstimate] = useState(null);
  const [batchRunId, setBatchRunId] = useState(null);
  const [batchRepo, setBatchRepo] = useState('');
  const [batchState, setBatchState] = useState(null);
  const [batchRunning, setBatchRunning] = useState(false);
  const [batchError, setBatchError] = useState(null);
  const [batchConsentVersionOld, setBatchConsentVersionOld] = useState(false);
  const [autoResumeWaiting, setAutoResumeWaiting] = useState(false);
  const retryAfterRef = useRef(0);
  const auto429AttemptsRef = useRef(0);
  const lastBatchPercentRef = useRef(0);
  const lastHealthPercentRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (!reposLoading && repos.length > 0) {
      markOnce('dashboard-repos-dropdown-render');
    }
  }, [reposLoading, repos.length]);

  const applyBatchSnapshot = useCallback((data, repoName) => {
    if (!data || typeof data !== 'object') return;
    if (typeof data.percent === 'number' && Number.isFinite(data.percent)) {
      lastBatchPercentRef.current = Math.max(0, Math.min(100, data.percent));
    }
    setBatchState(data);
    if (data.runId) {
      setBatchRunId(data.runId);
    }
    const resolvedRepo = data.repoFullName || repoName || '';
    if (resolvedRepo) {
      setBatchRepo(resolvedRepo);
    }
    if (data.report) {
      setHealthReport(data.report);
    }
    if (data.status === 'completed' || data.status === 'cancelled' || data.status === 'failed') {
      clearPersistedBatchRun();
      setAutoResumeWaiting(false);
      auto429AttemptsRef.current = 0;
      retryAfterRef.current = 0;
    } else if (data.runId) {
      persistBatchRun(data.runId, resolvedRepo);
    }
  }, []);

  // Resume an in-flight batch run after a page refresh (or pick up another tab's run).
  const refreshBatchStatus = useCallback(async (runIdArg, repoArg) => {
    const id = runIdArg || batchRunId;
    const repo = repoArg || batchRepo || selectedRepo;
    if (!id) return null;
    try {
      const res = await getBatchRunStatus(id, repo);
      if (!mountedRef.current) return null;
      applyBatchSnapshot(res.data, repo);
      return res.data;
    } catch (e) {
      if (e?.status === 404) {
        clearPersistedBatchRun();
        setBatchRunId(null);
        setBatchState(null);
      }
      return null;
    }
  }, [applyBatchSnapshot, batchRepo, batchRunId, selectedRepo]);

  useEffect(() => {
    const saved = readPersistedBatchRun();
    if (!saved) return;
    setBatchRunId(saved.runId);
    if (saved.repo) {
      setBatchRepo(saved.repo);
      setSelectedRepo((prev) => prev || saved.repo);
    }
    setBatchState({
      runId: saved.runId,
      repoFullName: saved.repo,
      status: 'running',
      percent: 0,
      message: 'Resuming saved batch run...',
      canContinue: true,
    });
    refreshBatchStatus(saved.runId, saved.repo);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Keep two tabs synchronized when the persisted run id changes in localStorage.
  useEffect(() => {
    const onStorage = (ev) => {
      if (ev.key !== BATCH_RUN_STORAGE_KEY) return;
      const saved = readPersistedBatchRun();
      if (!saved) return;
      setBatchRunId(saved.runId);
      if (saved.repo) setBatchRepo(saved.repo);
      refreshBatchStatus(saved.runId, saved.repo);
    };
    window.addEventListener('storage', onStorage);
    return () => window.removeEventListener('storage', onStorage);
  }, [refreshBatchStatus]);

  const validateBeforeRun = useCallback((requireCurrentVersion = false) => {
    const nextErrors = {};
    if (!selectedRepo && !batchRepo) {
      nextErrors.repo = 'Please select a repository before running the Health Agent.';
    }
    if (!consented) {
      nextErrors.consent = 'Please tick the AI consent box before running the Health Agent.';
    }
    if (requireCurrentVersion && consentRecord && consentRecord.version !== AI_CONSENT_VERSION) {
      setBatchConsentVersionOld(true);
      nextErrors.consent = 'Your AI consent version is outdated. Please re-consent to run batch.';
    } else if (requireCurrentVersion) {
      setBatchConsentVersionOld(false);
    }
    if (Object.keys(nextErrors).length > 0) {
      setFieldErrors(nextErrors);
      if (nextErrors.consent && consentRef.current) {
        consentRef.current.focus();
        consentRef.current.scrollIntoView?.({ behavior: 'smooth', block: 'center' });
      }
      return false;
    }
    setFieldErrors({});
    return true;
  }, [batchRepo, consentRecord, consented, selectedRepo]);

  const handleRunHealth = async ({ summaryOnly = false } = {}) => {
    if (!validateBeforeRun(false)) return;
    setHealthError(null);
    setLastSummaryOnly(summaryOnly);
    setHealthLoading(true);
    setSummaryRetrying(summaryOnly);
    lastHealthPercentRef.current = 0;
    setHealthProgress(summaryOnly ? 'Retrying summary...' : 'Starting health agent...');
    try {
      const res = await runHealthAgent(selectedRepo, {
        consent: consentRecord,
        summaryOnly,
        initialPercent: lastHealthPercentRef.current,
        onProgress: (p) => {
          const pct = typeof p.percent === 'number' && Number.isFinite(p.percent)
            ? p.percent
            : lastHealthPercentRef.current;
          lastHealthPercentRef.current = Math.max(lastHealthPercentRef.current, pct);
          setHealthProgress(`${p.message || p.status} (${lastHealthPercentRef.current}%)`);
        },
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

  const handleRequestBatchEstimate = async () => {
    if (!validateBeforeRun(true)) return;
    setBatchError(null);
    setEstimateLoading(true);
    try {
      const estRes = await getBatchEstimate(selectedRepo);
      setBatchEstimate(estRes.data || null);
    } catch (e) {
      setBatchError(e?.message || 'Failed to estimate repository batch cost.');
    } finally {
      setEstimateLoading(false);
    }
  };

  const executeBatchLoop = useCallback(async (repoName, existingRunId = null, loopOpts = {}) => {
    if (batchBusyRef.current) return;
    batchBusyRef.current = true;
    cancelRequestedRef.current = false;
    setBatchEstimate(null);
    setBatchError(null);
    setAutoResumeWaiting(false);
    setBatchRunning(true);

    let currentRunId = existingRunId;
    let nextRetryFailedOnly = Boolean(loopOpts?.retryFailedOnly);
    try {
      while (mountedRef.current && !cancelRequestedRef.current) {
        const res = await runBatchHealth(repoName, {
          runId: currentRunId || undefined,
          retryFailedOnly: nextRetryFailedOnly || undefined,
          consent: consentRecord,
          requireCurrentVersion: true,
          initialPercent: lastBatchPercentRef.current,
          onProgress: (p) => {
            if (!mountedRef.current) return;
            const rawPct = typeof p.percent === 'number' && Number.isFinite(p.percent) ? p.percent : null;
            const pct = rawPct !== null ? Math.max(lastBatchPercentRef.current, rawPct) : lastBatchPercentRef.current;
            lastBatchPercentRef.current = pct;
            setBatchState((prev) => ({
              ...(prev || {}),
              runId: p.runId || currentRunId || prev?.runId,
              repoFullName: repoName,
              status: p.status || 'running',
              percent: pct,
              message: p.message || prev?.message || 'Running batch...',
              processedPrs: p.processedPrs ?? prev?.processedPrs ?? 0,
              totalPrs: p.totalPrs ?? prev?.totalPrs ?? 0,
              processedIssues: p.processedIssues ?? prev?.processedIssues ?? 0,
              totalIssues: p.totalIssues ?? prev?.totalIssues ?? 0,
            }));
          },
        });
        nextRetryFailedOnly = false;

        const data = res?.data || {};
        if (data.runId) {
          currentRunId = data.runId;
        }
        if (!mountedRef.current) break;
        applyBatchSnapshot(data, repoName);

        if (data.status === 'paused') {
          setAutoResumeWaiting(true);
          break;
        }
        if (data.status !== 'running' || !data.hasMore) {
          break;
        }
      }
    } catch (e) {
      if (!mountedRef.current) return;
      if (e?.status === 409 || e?.code === 'RUN_LOCK_CONTENDED') {
        setBatchError('Another tab is currently running this batch. Showing latest progress.');
        if (currentRunId) {
          await refreshBatchStatus(currentRunId, repoName);
        }
      } else if (e?.status === 429) {
        const nextAttempt = auto429AttemptsRef.current + 1;
        if (nextAttempt > MAX_AUTO_429_RETRIES) {
          setAutoResumeWaiting(false);
          retryAfterRef.current = 0;
          setBatchState((prev) => (prev ? { ...prev, status: 'paused', paused: true } : prev));
          setBatchError(
            `Automatic retry limit reached (${MAX_AUTO_429_RETRIES}/${MAX_AUTO_429_RETRIES}). Click Continue to try again.`
          );
        } else {
          auto429AttemptsRef.current = nextAttempt;
          const waitSec = Math.max(5, Math.min(Number(e?.retryAfter) || 15, 120));
          retryAfterRef.current = Date.now() + waitSec * 1000;
          setAutoResumeWaiting(true);
          setBatchState((prev) => (prev ? { ...prev, status: 'paused', paused: true } : prev));
          setBatchError(
            `Rate limited; automatic retry ${nextAttempt}/${MAX_AUTO_429_RETRIES} in ${waitSec}s (or click Continue).`
          );
        }
      } else {
        setBatchError(e?.message || 'Batch run failed.');
      }
    } finally {
      batchBusyRef.current = false;
      if (mountedRef.current) {
        setBatchRunning(false);
      }
    }
  }, [applyBatchSnapshot, consentRecord, refreshBatchStatus]);

  const handleConfirmStartBatch = () => {
    if (!validateBeforeRun(true)) return;
    auto429AttemptsRef.current = 0;
    retryAfterRef.current = 0;
    lastBatchPercentRef.current = 0;
    executeBatchLoop(selectedRepo, null);
  };

  const handleRetryFailedItems = () => {
    const repo = batchRepo || selectedRepo;
    if (!repo || !batchRunId) return;
    if (!consented) {
      setFieldErrors({ consent: 'Please tick the AI consent box before retrying.' });
      return;
    }
    auto429AttemptsRef.current = 0;
    retryAfterRef.current = 0;
    executeBatchLoop(repo, batchRunId, { retryFailedOnly: true });
  };

  const handleContinueBatch = () => {
    const repo = batchRepo || selectedRepo;
    if (!repo || !batchRunId) return;
    if (!consented) {
      setFieldErrors({ consent: 'Please tick the AI consent box before continuing.' });
      return;
    }
    auto429AttemptsRef.current = 0;
    retryAfterRef.current = 0;
    executeBatchLoop(repo, batchRunId);
  };

  const handleCancelBatch = async () => {
    cancelRequestedRef.current = true;
    auto429AttemptsRef.current = 0;
    retryAfterRef.current = 0;
    setAutoResumeWaiting(false);
    const id = batchRunId;
    const repo = batchRepo || selectedRepo;
    if (!id) {
      setBatchEstimate(null);
      return;
    }
    try {
      const res = await cancelBatchRun(id, repo);
      if (!mountedRef.current) return;
      applyBatchSnapshot(res.data || { runId: id, status: 'cancelled', message: 'Batch cancelled by user.' }, repo);
    } catch (e) {
      if (!mountedRef.current) return;
      setBatchError(e?.message || 'Failed to cancel batch run.');
    }
  };

  // Automatic Continue after a quota pause once estimate reports quota is available again.
  useEffect(() => {
    if (
      !(batchState?.status === 'paused' || autoResumeWaiting) ||
      batchRunning ||
      !batchRunId ||
      !(batchRepo || selectedRepo) ||
      !consented ||
      cancelRequestedRef.current ||
      auto429AttemptsRef.current >= MAX_AUTO_429_RETRIES
    ) {
      return undefined;
    }
    setAutoResumeWaiting(true);
    let stopped = false;
    const repo = batchRepo || selectedRepo;
    const timer = setInterval(async () => {
      if (stopped || cancelRequestedRef.current || batchBusyRef.current) return;
      if (retryAfterRef.current && Date.now() < retryAfterRef.current) return;
      try {
        const est = await getBatchEstimate(repo);
        if (stopped || cancelRequestedRef.current) return;
        if (est?.data && est.data.quotaExhausted === false) {
          stopped = true;
          clearInterval(timer);
          setAutoResumeWaiting(false);
          executeBatchLoop(repo, batchRunId);
        }
      } catch {
        // Keep waiting calmly if estimate probe transiently fails
      }
    }, 2500);
    return () => {
      stopped = true;
      clearInterval(timer);
    };
  }, [autoResumeWaiting, batchRepo, batchRunId, batchRunning, batchState?.status, consented, executeBatchLoop, selectedRepo]);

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
            setBatchEstimate(null);
            if (fieldErrors.repo) setFieldErrors((p) => ({ ...p, repo: null }));
          }}
          className="glass-input text-sm py-1.5 px-3"
        >
          <option value="">Select a repo...</option>
          {sortedRepos.map((r) => (
            <option key={r.id} value={r.full_name}>{r.full_name}</option>
          ))}
        </select>
        <button
          type="button"
          onClick={() => handleRunHealth()}
          disabled={healthLoading || batchRunning}
          className="btn-accent text-sm py-1.5 px-4 disabled:opacity-50"
        >
          {healthLoading && !summaryRetrying ? 'Running...' : 'Run Health Check'}
        </button>
      </>
    );
  };

  const hasActiveOrFinishedBatch = Boolean(batchState);
  const canShowContinue =
    Boolean(batchRunId) &&
    !batchRunning &&
    batchState &&
    (batchState.status === 'paused' || batchState.status === 'running' || batchState.status === 'queued');
  const canShowCancel =
    Boolean(batchRunId) &&
    batchState &&
    (batchState.status === 'running' || batchState.status === 'paused' || batchState.status === 'queued');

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
        <div className="mb-3 p-3 rounded-lg border border-red-400/30 bg-red-500/10 text-red-100 text-sm">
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

          {/* Batch trigger button */}
          {!batchRunning && (
            <div className="mb-4 flex flex-wrap items-center gap-3">
              <button
                type="button"
                onClick={handleRequestBatchEstimate}
                disabled={!selectedRepo || healthLoading || estimateLoading}
                className="btn-ghost text-xs py-1.5 px-3 border border-accent/40 text-accent hover:bg-accent/10 disabled:opacity-50"
              >
                {estimateLoading ? 'Estimating...' : 'Review all PRs & issues (batch)'}
              </button>
            </div>
          )}

          {/* Inline estimate confirmation dialog */}
          {batchEstimate && (
            <div
              role="dialog"
              aria-label="Confirm batch health check"
              className="mb-4 p-4 bg-navy-800/90 rounded-xl border border-accent/30"
            >
              <div className="text-sm font-semibold text-white mb-2">
                Estimate for {batchEstimate.repoFullName || selectedRepo}
              </div>
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 mb-3 text-xs">
                <div className="p-2 bg-white/5 rounded-lg">
                  <div className="text-white/50">Open PRs</div>
                  <div className="text-lg font-bold text-accent">{batchEstimate.openPRs}</div>
                </div>
                <div className="p-2 bg-white/5 rounded-lg">
                  <div className="text-white/50">Open Issues</div>
                  <div className="text-lg font-bold text-yellow-400">{batchEstimate.openIssues}</div>
                </div>
                <div className="p-2 bg-white/5 rounded-lg">
                  <div className="text-white/50">Est. AI calls</div>
                  <div className="text-lg font-bold text-white">{batchEstimate.aiCalls}</div>
                  <div className="text-[11px] text-white/40">{batchEstimate.cachedReviews} cached</div>
                </div>
                <div className="p-2 bg-white/5 rounded-lg">
                  <div className="text-white/50">Batches / Quota</div>
                  <div className="text-lg font-bold text-white">{batchEstimate.batches}</div>
                  <div className="text-[11px] text-white/40">
                    {batchEstimate.remainingQuota} left
                    {batchEstimate.quotaExhausted ? ' (exhausted)' : ''}
                  </div>
                </div>
              </div>
              <p className="text-xs text-white/60 mb-3">
                This will review all {batchEstimate.openPRs} open PRs and triage all {batchEstimate.openIssues} open
                issues across ~{batchEstimate.batches} batches (plus final summary).
              </p>
              <div className="flex gap-2">
                <button
                  type="button"
                  onClick={handleConfirmStartBatch}
                  className="btn-accent text-xs py-1.5 px-4"
                >
                  Confirm &amp; Start
                </button>
                <button
                  type="button"
                  onClick={() => setBatchEstimate(null)}
                  className="btn-ghost text-xs py-1.5 px-3 border border-white/15"
                >
                  Dismiss
                </button>
              </div>
            </div>
          )}

          {batchError && (
            <div role="alert" className="mb-3 p-3 rounded-lg border border-amber-400/30 bg-amber-500/10 text-amber-100 text-xs">
              {batchError}
            </div>
          )}

          {/* Active / paused / finished batch status card */}
          {hasActiveOrFinishedBatch && (
            <div
              data-testid="batch-status-card"
              className="mb-4 p-4 bg-navy-800/80 rounded-xl border border-white/10"
            >
              <div className="flex flex-wrap items-center justify-between gap-2 mb-2">
                <div className="text-xs font-medium text-white/80">
                  Batch status:{' '}
                  <span
                    className={
                      batchState.status === 'completed'
                        ? 'text-emerald-300'
                        : batchState.status === 'paused'
                          ? 'text-amber-300'
                          : batchState.status === 'cancelled' || batchState.status === 'failed'
                            ? 'text-red-300'
                            : 'text-accent'
                    }
                  >
                    {batchState.status}
                  </span>
                </div>
                <div className="text-[11px] text-white/45 font-mono">
                  {(batchState.processedPrs ?? 0) + (batchState.processedIssues ?? 0)}/
                  {(batchState.totalPrs ?? 0) + (batchState.totalIssues ?? 0)} items · PRs{' '}
                  {batchState.processedPrs ?? 0}/{batchState.totalPrs ?? 0} · Issues{' '}
                  {batchState.processedIssues ?? 0}/{batchState.totalIssues ?? 0} · Batch{' '}
                  {batchState.currentBatch ?? 0}/{batchState.totalBatches ?? 0} · AI calls{' '}
                  {batchState.aiCallsTotal ?? 0}
                  {(batchState.failedPrs ?? 0) > 0 ? ` · Failed ${batchState.failedPrs}` : ''}
                </div>
              </div>

              <ProgressBar
                percent={batchState.percent ?? 0}
                status={batchState.status}
                message={batchState.message || batchState.pauseReason || ''}
              />

              {batchState.status === 'paused' && autoResumeWaiting && (
                <div className="mt-2 text-xs text-amber-200">
                  Checking quota to continue automatically...
                </div>
              )}

              {Array.isArray(batchState.failedPrDetails) && batchState.failedPrDetails.length > 0 && (
                <div className="mt-2 p-2 rounded border border-amber-400/20 bg-amber-500/5 text-xs text-amber-100/80 space-y-1">
                  <div className="font-medium text-amber-200">
                    {batchState.failedPrDetails.length} item(s) could not be analyzed:
                  </div>
                  {batchState.failedPrDetails.slice(0, 5).map((item, idx) => (
                    <div key={item.number ?? idx} className="truncate font-mono text-[11px] text-white/60">
                      #{item.number}: {item.error || item.code || 'Review failed'}
                    </div>
                  ))}
                </div>
              )}

              <div className="mt-3 flex flex-wrap gap-2">
                {(batchState.failedPrs ?? 0) > 0 && !batchRunning && batchRunId && batchState.status !== 'cancelled' && (
                  <button
                    type="button"
                    onClick={handleRetryFailedItems}
                    className="btn-ghost text-xs py-1.5 px-3 border border-amber-400/40 text-amber-100 hover:bg-amber-500/20"
                  >
                    Retry failed items only ({batchState.failedPrs})
                  </button>
                )}
                {canShowContinue && (
                  <button
                    type="button"
                    onClick={handleContinueBatch}
                    className="btn-accent text-xs py-1.5 px-4"
                  >
                    Continue
                  </button>
                )}
                {canShowCancel && (
                  <button
                    type="button"
                    onClick={handleCancelBatch}
                    className="btn-ghost text-xs py-1.5 px-3 border border-red-400/40 text-red-100 hover:bg-red-500/20"
                  >
                    Cancel
                  </button>
                )}
                {(batchState.status === 'completed' || batchState.status === 'cancelled' || batchState.status === 'failed') && (
                  <button
                    type="button"
                    onClick={() => {
                      clearPersistedBatchRun();
                      setBatchState(null);
                      setBatchRunId(null);
                      setBatchError(null);
                    }}
                    className="btn-ghost text-xs py-1.5 px-3 border border-white/15"
                  >
                    Clear status
                  </button>
                )}
              </div>
            </div>
          )}

          {healthProgress && (
            <div className="mb-3 text-xs text-accent animate-pulse">{healthProgress}</div>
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

                <div className="text-sm text-white/75 markdown-prose max-w-none">
                  <ReactMarkdown
                    urlTransform={safeMarkdownUrlTransform}
                    components={SAFE_MARKDOWN_COMPONENTS}
                    remarkPlugins={[remarkGfm]}
                  >
                    {fixHeadingSpacing(stripMarkdownFence(healthReport.healthSummary || ''))}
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
