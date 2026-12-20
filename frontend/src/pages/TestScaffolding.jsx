// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useState, useRef, useEffect } from 'react';
import { useSearchParams } from 'react-router-dom';
import PageShell from '../components/layout/PageShell';
import GlassCard from '../components/layout/GlassCard';
import { ProgressBar } from '../components/shared/Loader';
import EmptyState from '../components/shared/EmptyState';
import SkeletonLoader from '../components/shared/SkeletonLoader';
import RepoSelect from '../components/shared/RepoSelect';
import ErrorNotice from '../components/shared/ErrorNotice';
import ConsentCheckbox from '../components/shared/ConsentCheckbox';
import { generateTests, commitTest } from '../api/client';
import { useJobStatus } from '../hooks/useJobStatus';
import { useRepos } from '../hooks/useRepos';
import { useAiConsent } from '../hooks/useAiConsent';
import { parseTestScaffoldSearchParams } from '../utils/featureHelpers';

export default function TestScaffolding() {
  const { repos, loading: reposLoading, error: reposError, errorDetails: reposErrorDetails, fetchRepos } = useRepos();
  const { consented, consentRecord, setConsented } = useAiConsent();
  const consentRef = useRef(null);
  const [searchParams] = useSearchParams();

  const [repo, setRepo] = useState(() => parseTestScaffoldSearchParams(searchParams).repo);
  const [filePath, setFilePath] = useState(() => parseTestScaffoldSearchParams(searchParams).filePath);
  const [functionName, setFunctionName] = useState(() => parseTestScaffoldSearchParams(searchParams).functionName);

  useEffect(() => {
    const next = parseTestScaffoldSearchParams(searchParams);
    if (next.repo) setRepo(next.repo);
    if (next.filePath) setFilePath(next.filePath);
    if (next.functionName) setFunctionName(next.functionName);
  }, [searchParams]);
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
    if (!filePath.trim()) {
      nextErrors.filePath = 'Please enter a repository-relative file path (e.g. src/utils.py).';
    }
    if (!consented) {
      nextErrors.consent = 'Please tick the AI consent box before generating tests.';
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
    setStreamStatus({ status: 'queued', percent: 5, message: 'Starting test generation...' });

    try {
      const res = await generateTests(repo, filePath.trim(), functionName.trim() || undefined, {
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
      const testPath = `tests/test_${filePath.trim().split('/').pop()}`;
      await commitTest(repo, testPath, result.generatedTest, 'test: add generated unit tests');
      setActionMsg({ type: 'success', text: `Test file committed to ${repo}!` });
    } catch (e) {
      setActionMsg({ type: 'error', text: e.message || 'Failed to commit' });
    } finally {
      setCommitting(false);
    }
  };

  const copyToClipboard = () => {
    navigator.clipboard.writeText(result?.generatedTest || '');
    setActionMsg({ type: 'success', text: 'Copied to clipboard!' });
  };

  return (
    <PageShell title="🧪 Test Generator" subtitle="Generate unit tests for any file or function">
      {/* Input */}
      <GlassCard className="mb-8">
        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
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
              perfMarkName="test-scaffold-repos-dropdown-render"
            />
            {fieldErrors.repo && (
              <p role="alert" className="text-xs text-red-300 mt-1.5">{fieldErrors.repo}</p>
            )}
          </div>
          <div>
            <label htmlFor="test-file-path-input" className="text-xs text-white/40 mb-1 block">File Path</label>
            <input
              id="test-file-path-input"
              type="text"
              placeholder="src/utils.py"
              value={filePath}
              aria-invalid={Boolean(fieldErrors.filePath)}
              onChange={(e) => {
                setFilePath(e.target.value);
                if (fieldErrors.filePath) setFieldErrors((p) => ({ ...p, filePath: null }));
              }}
              className="glass-input w-full"
            />
            {fieldErrors.filePath && (
              <p role="alert" className="text-xs text-red-300 mt-1.5">{fieldErrors.filePath}</p>
            )}
          </div>
          <div>
            <label htmlFor="test-function-input" className="text-xs text-white/40 mb-1 block">Function (optional)</label>
            <input
              id="test-function-input"
              type="text"
              placeholder="my_function"
              value={functionName}
              onChange={(e) => setFunctionName(e.target.value)}
              className="glass-input w-full"
            />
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
          onClick={handleGenerate}
          disabled={loading}
          className="btn-accent mt-4 disabled:opacity-50"
        >
          {loading ? 'Generating...' : 'Generate Tests'}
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
            <div>
              <h3 className="text-lg font-semibold text-white">Generated Tests</h3>
              <p className="text-xs text-white/40 mt-1">
                Language: {result.language} • Framework: {result.testFramework} • AI: {result.aiProvider}
              </p>
            </div>
            <div className="flex gap-2">
              <button type="button" onClick={copyToClipboard} className="btn-ghost text-sm">📋 Copy</button>
              <button type="button" onClick={handleCommit} disabled={committing} className="btn-accent text-sm disabled:opacity-50">
                {committing ? 'Committing...' : '📤 Create File in Repo'}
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
          <div className="code-block max-h-[600px] overflow-auto">
            <pre className="text-sm text-white/80 whitespace-pre-wrap">{result.generatedTest}</pre>
          </div>
        </GlassCard>
      )}

      {loading && !result && (
        <GlassCard>
          <SkeletonLoader />
        </GlassCard>
      )}

      {!result && !loading && !error && (
        <EmptyState icon="🧪" title="Generate test scaffolding" message="Provide a repository and file path to auto-generate unit tests." />
      )}
    </PageShell>
  );
}
