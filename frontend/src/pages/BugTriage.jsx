// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useState, useRef } from 'react';
import PageShell from '../components/layout/PageShell';
import GlassCard from '../components/layout/GlassCard';
import { ProgressBar } from '../components/shared/Loader';
import Badge from '../components/shared/Badge';
import EmptyState from '../components/shared/EmptyState';
import SkeletonLoader from '../components/shared/SkeletonLoader';
import RepoSelect from '../components/shared/RepoSelect';
import ErrorNotice from '../components/shared/ErrorNotice';
import ConsentCheckbox from '../components/shared/ConsentCheckbox';
import { analyzeIssue, applyLabels } from '../api/client';
import { useJobStatus } from '../hooks/useJobStatus';
import { useRepos } from '../hooks/useRepos';
import { useAiConsent } from '../hooks/useAiConsent';
import { validatePositiveNumberInput } from '../utils/aiConsent';

export default function BugTriage() {
  const { repos, loading: reposLoading, error: reposError, errorDetails: reposErrorDetails, fetchRepos } = useRepos();
  const { consented, consentRecord, setConsented } = useAiConsent();
  const consentRef = useRef(null);

  const [repo, setRepo] = useState('');
  const [issueNumber, setIssueNumber] = useState('');
  const [fieldErrors, setFieldErrors] = useState({});
  const [loading, setLoading] = useState(false);
  const [report, setReport] = useState(null);
  const [error, setError] = useState(null);
  const [jobId, setJobId] = useState(null);
  const [streamStatus, setStreamStatus] = useState(null);
  const [applying, setApplying] = useState(false);
  const [actionMsg, setActionMsg] = useState(null);

  const repoId = repo.replace('/', '_');
  const rtdbStatus = useJobStatus(repoId, jobId, loading && !streamStatus);
  const jobStatus = streamStatus || rtdbStatus;

  const handleAnalyze = async () => {
    const nextErrors = {};
    if (!repo) {
      nextErrors.repo = 'Please select a repository from the dropdown.';
    }
    const issueErr = validatePositiveNumberInput(issueNumber, 'issue number');
    if (issueErr) {
      nextErrors.issueNumber = issueErr;
    }
    if (!consented) {
      nextErrors.consent = 'Please tick the AI consent box before running issue triage.';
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
    setStreamStatus({ status: 'queued', percent: 5, message: 'Starting triage...' });

    try {
      const res = await analyzeIssue(repo, parseInt(issueNumber, 10), {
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

  const handleApplyLabels = async () => {
    if (!report?.labels) return;
    setApplying(true);
    setActionMsg(null);
    try {
      await applyLabels(repo, parseInt(issueNumber, 10), report.labels);
      setActionMsg({ type: 'success', text: 'Labels applied to GitHub issue!' });
    } catch (e) {
      setActionMsg({ type: 'error', text: e.message || 'Failed to apply labels' });
    } finally {
      setApplying(false);
    }
  };

  const severityColors = {
    P0: 'critical',
    P1: 'critical',
    P2: 'warning',
    P3: 'info',
  };

  return (
    <PageShell title="🐛 Bug Triage" subtitle="Smart label, severity, and owner suggestions for GitHub issues">
      {/* Input */}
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
              perfMarkName="bug-triage-repos-dropdown-render"
            />
            {fieldErrors.repo && (
              <p role="alert" className="text-xs text-red-300 mt-1.5">{fieldErrors.repo}</p>
            )}
          </div>
          <div>
            <label htmlFor="issue-number-input" className="text-xs text-white/40 mb-1 block">Issue Number</label>
            <input
              id="issue-number-input"
              type="text"
              inputMode="numeric"
              placeholder="#42"
              value={issueNumber}
              aria-invalid={Boolean(fieldErrors.issueNumber)}
              onChange={(e) => {
                setIssueNumber(e.target.value);
                if (fieldErrors.issueNumber) setFieldErrors((p) => ({ ...p, issueNumber: null }));
              }}
              className="glass-input w-full"
            />
            {fieldErrors.issueNumber && (
              <p role="alert" className="text-xs text-red-300 mt-1.5">{fieldErrors.issueNumber}</p>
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
          {loading ? 'Analyzing...' : 'Triage Issue'}
        </button>
      </GlassCard>

      {/* Progress */}
      {jobStatus && jobStatus.status !== 'done' && (
        <GlassCard className="mb-6">
          <ProgressBar percent={jobStatus.percent || 0} status={jobStatus.status} message={jobStatus.message} />
        </GlassCard>
      )}

      {error && (
        <div className="mb-6">
          <ErrorNotice error={error} onRetry={handleAnalyze} />
        </div>
      )}

      {/* Results */}
      {report && (
        <div className="space-y-6">
          {actionMsg && (
            <p
              role="alert"
              className={`text-xs ${actionMsg.type === 'success' ? 'text-green-400' : 'text-red-300'}`}
            >
              {actionMsg.text}
            </p>
          )}
          <div className="grid grid-cols-1 md:grid-cols-3 gap-6">
            <GlassCard className="text-center">
              <h4 className="text-xs text-white/40 mb-2">Severity</h4>
              <div className="text-4xl font-bold mb-1">
                <Badge type={severityColors[report.severity] || 'info'}>
                  {report.severity}
                </Badge>
              </div>
            </GlassCard>

            <GlassCard className="text-center">
              <h4 className="text-xs text-white/40 mb-2">Likely Owner</h4>
              <div
                className="text-xl font-semibold text-accent truncate"
                title={report.likelyOwner || 'Unknown'}
              >
                {report.likelyOwner || 'Unknown'}
              </div>
            </GlassCard>

            <GlassCard>
              <div className="flex items-center justify-between mb-2">
                <h4 className="text-xs text-white/40">Suggested Labels</h4>
                <button
                  type="button"
                  onClick={handleApplyLabels}
                  disabled={applying}
                  className="text-xs text-accent hover:text-accent-light disabled:opacity-50"
                >
                  {applying ? 'Applying...' : 'Apply to GitHub'}
                </button>
              </div>
              <div className="flex flex-wrap gap-2">
                {report.labels?.map((label) => (
                  <Badge key={label} type="info">{label}</Badge>
                ))}
              </div>
            </GlassCard>
          </div>

          <GlassCard>
            <h3 className="text-lg font-semibold text-white mb-3">AI Reasoning</h3>
            <p className="text-sm text-white/60 leading-relaxed">{report.reasoning}</p>
            <p className="text-xs text-white/30 mt-4">AI Provider: {report.aiProvider}</p>
          </GlassCard>

          {report.potentialDuplicates?.length > 0 && (
            <GlassCard>
              <h3 className="text-lg font-semibold text-white mb-3">Potential Duplicates</h3>
              <div className="space-y-2">
                {report.potentialDuplicates.map((dup) => (
                  <div key={dup.number} className="p-3 bg-white/5 rounded-lg flex items-center justify-between">
                    <span className="text-sm text-white/70">#{dup.number}: {dup.title}</span>
                    <span className="text-xs text-accent">{Math.round(dup.similarity * 100)}% match</span>
                  </div>
                ))}
              </div>
            </GlassCard>
          )}
        </div>
      )}

      {loading && !report && (
        <GlassCard>
          <SkeletonLoader />
        </GlassCard>
      )}

      {!report && !loading && !error && (
        <EmptyState icon="🐛" title="Enter an issue to triage" message="Provide a repository and issue number for AI-powered triage." />
      )}
    </PageShell>
  );
}
