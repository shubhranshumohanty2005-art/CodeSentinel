// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useState, useRef } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import PageShell from '../components/layout/PageShell';
import GlassCard from '../components/layout/GlassCard';
import { ProgressBar } from '../components/shared/Loader';
import EmptyState from '../components/shared/EmptyState';
import SkeletonLoader from '../components/shared/SkeletonLoader';
import { isExternalHttpUrl, safeMarkdownUrlTransform, stripMarkdownFence, fixHeadingSpacing } from '../utils/markdownSafety';
import RepoSelect from '../components/shared/RepoSelect';
import ErrorNotice from '../components/shared/ErrorNotice';
import ConsentCheckbox from '../components/shared/ConsentCheckbox';
import { generateDocs, commitDocs } from '../api/client';
import { useJobStatus } from '../hooks/useJobStatus';
import { useRepos } from '../hooks/useRepos';
import { useAiConsent } from '../hooks/useAiConsent';
import { AI_CONSENT_VERSION } from '../utils/aiConsent';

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

export default function DocsGenerator() {
  const { repos, loading: reposLoading, error: reposError, errorDetails: reposErrorDetails, fetchRepos } = useRepos();
  const { consented, consentRecord, setConsented } = useAiConsent();
  const consentRef = useRef(null);

  const [repo, setRepo] = useState('');
  const [mode, setMode] = useState('readme');
  const [baseRef, setBaseRef] = useState('');
  const [headRef, setHeadRef] = useState('');
  const [fieldErrors, setFieldErrors] = useState({});
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);
  const [jobId, setJobId] = useState(null);
  const [streamStatus, setStreamStatus] = useState(null);
  const [committing, setCommitting] = useState(false);
  const [actionMsg, setActionMsg] = useState(null);

  const repoId = repo.replace('/', '_');
  const rtdbStatus = useJobStatus(repoId, jobId, loading && !streamStatus);
  const jobStatus = streamStatus || rtdbStatus;

  const handleGenerate = async () => {
    const nextErrors = {};
    if (!repo) {
      nextErrors.repo = 'Please select a repository from the dropdown.';
    }
    if (!consented) {
      nextErrors.consent = 'Please tick the AI consent box before generating documentation.';
    }
    // Check if consent version is old for batch operations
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
    setLoading(true);
    setError(null);
    setActionMsg(null);
    setResult(null);
    setStreamStatus({ status: 'queued', percent: 5, message: `Starting ${mode} generation...` });

    try {
      const res = await generateDocs(repo, mode, baseRef || undefined, headRef || undefined, {
        consent: consentRecord,
        onProgress: (p) => setStreamStatus(p),
      });
      setResult(res.data.result);
      setJobId(res.data.job_id);
      setStreamStatus(null);
    } catch (e) {
      setError(e);
      setStreamStatus(null);
    } finally {
      setLoading(false);
    }
  };

  const handleCommit = async () => {
    if (!result) return;
    setCommitting(true);
    setActionMsg(null);
    try {
      const filePath = mode === 'changelog' ? 'CHANGELOG.md' : 'README.md';
      await commitDocs(repo, filePath, result.content, `docs: update ${filePath}`);
      setActionMsg({ type: 'success', text: `${filePath} committed to ${repo}!` });
    } catch (e) {
      setActionMsg({ type: 'error', text: e.message || 'Failed to commit' });
    } finally {
      setCommitting(false);
    }
  };

  const copyToClipboard = () => {
    navigator.clipboard.writeText(result?.content || '');
    setActionMsg({ type: 'success', text: 'Copied to clipboard!' });
  };

  return (
    <PageShell title="📝 Docs & Changelog" subtitle="Generate README sections and changelog entries from your repository">
      {/* Input form */}
      <GlassCard className="mb-8">
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4 mb-4">
          <div>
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
              perfMarkName="docs-repos-dropdown-render"
            />
            {fieldErrors.repo && (
              <p role="alert" className="text-xs text-red-300 mt-1.5">{fieldErrors.repo}</p>
            )}
          </div>
          <div>
            <label className="text-xs text-white/40 mb-1 block">Mode</label>
            <select
              value={mode}
              onChange={(e) => setMode(e.target.value)}
              className="glass-input w-full"
            >
              <option value="readme">README Generation</option>
              <option value="changelog">Changelog Generation</option>
            </select>
          </div>
        </div>

        {mode === 'changelog' && (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4 mb-4">
            <div>
              <label className="text-xs text-white/40 mb-1 block">Base Ref</label>
              <input
                type="text"
                placeholder="main~10 or v1.0.0"
                value={baseRef}
                onChange={(e) => setBaseRef(e.target.value)}
                className="glass-input w-full"
              />
            </div>
            <div>
              <label className="text-xs text-white/40 mb-1 block">Head Ref</label>
              <input
                type="text"
                placeholder="main or HEAD"
                value={headRef}
                onChange={(e) => setHeadRef(e.target.value)}
                className="glass-input w-full"
              />
            </div>
          </div>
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

        <button
          type="button"
          onClick={handleGenerate}
          disabled={loading}
          className="btn-accent disabled:opacity-50"
        >
          {loading ? 'Generating...' : `Generate ${mode === 'changelog' ? 'Changelog' : 'README'}`}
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
          <ErrorNotice error={error} onRetry={handleGenerate} />
        </div>
      )}

      {/* Result */}
      {result && (
        <GlassCard>
          <div className="flex items-center justify-between mb-4">
            <h3 className="text-lg font-semibold text-white">Generated {mode === 'changelog' ? 'Changelog' : 'README'}</h3>
            <div className="flex gap-2">
              <button type="button" onClick={copyToClipboard} className="btn-ghost text-sm">📋 Copy</button>
              <button type="button" onClick={handleCommit} disabled={committing} className="btn-accent text-sm disabled:opacity-50">
                {committing ? 'Committing...' : '📤 Commit to Repo'}
              </button>
            </div>
          </div>
          {actionMsg && (
            <p
              role="alert"
              className={`text-xs mb-3 ${actionMsg.type === 'success' ? 'text-green-400' : 'text-red-300'}`}
            >
              {actionMsg.text}
            </p>
          )}
          <div className="p-4 bg-navy-800 rounded-xl border border-white/5 markdown-prose overflow-auto max-h-[600px]">
            <ReactMarkdown
              urlTransform={safeMarkdownUrlTransform}
              components={SAFE_MARKDOWN_COMPONENTS}
              remarkPlugins={[remarkGfm]}
            >
              {fixHeadingSpacing(stripMarkdownFence(result.content))}
            </ReactMarkdown>
          </div>
          <p className="text-xs text-white/30 mt-2">AI Provider: {result.aiProvider}</p>
        </GlassCard>
      )}

      {loading && !result && (
        <GlassCard>
          <SkeletonLoader />
        </GlassCard>
      )}

      {!result && !loading && !error && (
        <EmptyState icon="📝" title="Generate documentation" message="Enter a repository to auto-generate a README or changelog." />
      )}
    </PageShell>
  );
}
