// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useState, useRef } from 'react';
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
import { analyzePR, postPRToGithub } from '../api/client';
import { useJobStatus } from '../hooks/useJobStatus';
import { useRepos } from '../hooks/useRepos';
import { useAiConsent } from '../hooks/useAiConsent';
import { validatePositiveNumberInput } from '../utils/aiConsent';

export default function PRReview() {
  const { repos, loading: reposLoading, error: reposError, errorDetails: reposErrorDetails, fetchRepos } = useRepos();
  const { consented, consentRecord, setConsented } = useAiConsent();
  const consentRef = useRef(null);

  const [repo, setRepo] = useState('');
  const [prNumber, setPrNumber] = useState('');
  const [fieldErrors, setFieldErrors] = useState({});
  const [loading, setLoading] = useState(false);
  const [report, setReport] = useState(null);
  const [error, setError] = useState(null);
  const [jobId, setJobId] = useState(null);
  const [streamStatus, setStreamStatus] = useState(null);
  const [posting, setPosting] = useState(false);
  const [actionMsg, setActionMsg] = useState(null);

  const repoId = repo.replace('/', '_');
  const rtdbStatus = useJobStatus(repoId, jobId, loading && !streamStatus);
  const jobStatus = streamStatus || rtdbStatus;

  const handleAnalyze = async () => {
    const nextErrors = {};
    if (!repo) {
      nextErrors.repo = 'Please select a repository from the dropdown.';
    }
    const prErr = validatePositiveNumberInput(prNumber, 'PR number');
    if (prErr) {
      nextErrors.prNumber = prErr;
    }
    if (!consented) {
      nextErrors.consent = 'Please tick the AI consent box before running PR analysis.';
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
    setLoading(true);
    setError(null);
    setActionMsg(null);
    setReport(null);
    setStreamStatus({ status: 'queued', percent: 5, message: 'Starting PR review...' });

    try {
      const res = await analyzePR(repo, parseInt(prNumber, 10), {
        consent: consentRecord,
        onProgress: (p) => setStreamStatus(p),
      });
      setReport(res.data.report);
      setJobId(res.data.job_id);
      setStreamStatus(null);
    } catch (e) {
      setError(e);
      setStreamStatus(null);
    } finally {
      setLoading(false);
    }
  };

  const handlePostToGithub = async () => {
    setPosting(true);
    setActionMsg(null);
    try {
      await postPRToGithub(repo, parseInt(prNumber, 10));
      setActionMsg({ type: 'success', text: 'Review posted to GitHub successfully!' });
    } catch (e) {
      setActionMsg({ type: 'error', text: e.message || 'Failed to post review' });
    } finally {
      setPosting(false);
    }
  };

  return (
    <PageShell title="🔍 PR Reviewer" subtitle="Analyze pull requests for bugs, style issues, and security vulnerabilities">
      {/* Input form */}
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
              perfMarkName="pr-review-repos-dropdown-render"
            />
            {fieldErrors.repo && (
              <p role="alert" className="text-xs text-red-300 mt-1.5">{fieldErrors.repo}</p>
            )}
          </div>
          <div>
            <label htmlFor="pr-number-input" className="text-xs text-white/40 mb-1 block">PR Number</label>
            <input
              id="pr-number-input"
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

        <button
          type="button"
          onClick={handleAnalyze}
          disabled={loading}
          className="btn-accent mt-4 disabled:opacity-50"
        >
          {loading ? 'Analyzing...' : 'Analyze PR'}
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
          <ErrorNotice error={error} onRetry={handleAnalyze} />
        </div>
      )}

      {/* Results */}
      {report && (
        <div className="space-y-6">
          <div className="grid grid-cols-1 md:grid-cols-3 gap-6">
            <GlassCard className="flex justify-center">
              <RiskScoreGauge score={report.riskScore || 0} />
            </GlassCard>
            <GlassCard className="md:col-span-2">
              <h3 className="text-lg font-semibold text-white mb-2">Summary</h3>
              <p className="text-sm text-white/60 leading-relaxed">{report.summary}</p>
              <div className="flex gap-2 mt-4">
                <span className="text-xs text-white/30">
                  {report.filesAnalyzed} files analyzed • {report.comments?.length || 0} issues found
                  • AI: {report.aiProvider}
                </span>
              </div>
            </GlassCard>
          </div>

          <GlassCard>
            <div className="flex items-center justify-between mb-4">
              <h3 className="text-lg font-semibold text-white">Review Comments</h3>
              <button
                type="button"
                onClick={handlePostToGithub}
                disabled={posting}
                className="btn-ghost text-sm disabled:opacity-50"
              >
                {posting ? 'Posting...' : '📤 Post to GitHub'}
              </button>
            </div>
            {actionMsg && (
              <p
                role="alert"
                className={`text-xs mb-3 ${actionMsg.type === 'success' ? 'text-green-400' : 'text-red-300'}`}
              >
                {actionMsg.text}
              </p>
            )}
            {report.comments?.length === 0 ? (
              <EmptyState icon="✅" title="No issues found" message="This PR looks clean!" />
            ) : (
              <div className="space-y-3">
                {report.comments?.map((comment, i) => (
                  <div key={i} className="p-4 bg-white/5 rounded-xl border border-white/5">
                    <div className="flex items-center gap-2 mb-2">
                      <Badge type={comment.severity}>{comment.severity}</Badge>
                      <span className="text-xs font-mono text-white/40">{comment.file}</span>
                      {comment.line > 0 && (
                        <span className="text-xs text-white/30">line {comment.line}</span>
                      )}
                    </div>
                    <p className="text-sm text-white/70">{comment.comment}</p>
                  </div>
                ))}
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
          icon="🔍"
          title="Enter a PR to review"
          message="Provide a repository and PR number to start an AI-powered code review."
        />
      )}
    </PageShell>
  );
}
