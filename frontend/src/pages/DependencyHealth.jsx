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
import { runDepHealth } from '../api/client';
import { useJobStatus } from '../hooks/useJobStatus';
import { useRepos } from '../hooks/useRepos';
import { useAiConsent } from '../hooks/useAiConsent';
import {
  getGradeMeta,
  sortDepPackagesByRisk,
  buildDepHealthMarkdown,
  maskSensitiveSnippet,
} from '../utils/featureHelpers';

async function copyToClipboard(text) {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return true;
  }
  return false;
}

function HealthScoreGauge({ score = 0, gradeMeta }) {
  const clamped = Math.max(0, Math.min(100, Number.isFinite(Number(score)) ? Number(score) : 0));
  const getColor = (s) => {
    if (s >= 90) return '#22C55E';
    if (s >= 80) return '#00D4FF';
    if (s >= 70) return '#EAB308';
    if (s >= 55) return '#F97316';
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
          <span className="text-3xl font-bold" style={{ color }}>{clamped}</span>
          <span className="text-xs text-white/40">/ 100</span>
        </div>
      </div>
      <Badge type={gradeMeta.badgeType}>Grade {gradeMeta.grade}</Badge>
    </div>
  );
}

export default function DependencyHealth() {
  const { repos, loading: reposLoading, error: reposError, errorDetails: reposErrorDetails, fetchRepos } = useRepos();
  const { consented, consentRecord, setConsented } = useAiConsent();
  const consentRef = useRef(null);

  const [repo, setRepo] = useState('');
  const [branch, setBranch] = useState('');
  const [includeAi, setIncludeAi] = useState(true);
  const [fieldErrors, setFieldErrors] = useState({});
  const [loading, setLoading] = useState(false);
  const [report, setReport] = useState(null);
  const [checkedRepo, setCheckedRepo] = useState('');
  const [error, setError] = useState(null);
  const [jobId, setJobId] = useState(null);
  const [streamStatus, setStreamStatus] = useState(null);
  const [copiedReport, setCopiedReport] = useState(false);
  const [copyMsg, setCopyMsg] = useState(null);

  const repoId = repo.replace('/', '_');
  const rtdbStatus = useJobStatus(repoId, jobId, loading && !streamStatus);
  const jobStatus = streamStatus || rtdbStatus;

  const packages = useMemo(
    () => sortDepPackagesByRisk(report?.packages || report?.dependencies),
    [report?.packages, report?.dependencies]
  );
  const healthScore = Number.isFinite(Number(report?.score ?? report?.healthScore))
    ? Number(report?.score ?? report?.healthScore)
    : 0;
  const gradeMeta = useMemo(() => getGradeMeta(report?.grade, healthScore), [report?.grade, healthScore]);

  const counts = useMemo(() => {
    const c = report?.counts || report?.summary || {};
    return {
      vulnerable: c.vulnerable ?? report?.vulnerableCount ?? packages.filter((p) => p.vulnerabilities.length > 0).length,
      outdated: c.outdated ?? report?.outdatedCount ?? packages.filter((p) => p.isOutdated).length,
      deprecated: c.deprecated ?? report?.deprecatedCount ?? packages.filter((p) => p.isDeprecated).length,
      unmaintained:
        c.unmaintained ??
        c.possiblyUnmaintained ??
        report?.possiblyUnmaintainedCount ??
        packages.filter((p) => p.isUnmaintained).length,
      unknownLicense:
        c.unknownLicense ?? report?.unknownLicenseCount ?? packages.filter((p) => p.hasUnknownLicense).length,
    };
  }, [report, packages]);

  const aiActions = useMemo(() => {
    if (Array.isArray(report?.aiActions)) return report.aiActions;
    if (Array.isArray(report?.aiSummary?.topActions)) return report.aiSummary.topActions;
    if (Array.isArray(report?.aiSummary?.actions)) return report.aiSummary.actions;
    return [];
  }, [report]);

  const handleCheck = async ({ isRetry = false } = {}) => {
    setError(null);
    const nextErrors = {};
    if (!repo) {
      nextErrors.repo = 'Please select a repository from the dropdown.';
    }
    if (includeAi && !consented) {
      nextErrors.consent = 'Please tick the AI consent box before running an AI-assisted dependency check.';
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
    setCopyMsg(null);
    setCopiedReport(false);
    setReport(null);
    setStreamStatus({ status: 'queued', percent: 5, message: 'Checking dependency manifests...' });

    try {
      const res = await runDepHealth(repo, branch.trim(), {
        includeAi,
        consent: includeAi ? consentRecord : null,
        refreshToken: isRetry,
        onProgress: (p) => setStreamStatus((prev) => ({ ...(prev || {}), ...p })),
      });
      setReport(res.data.report || res.data);
      setCheckedRepo(repo);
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
    const targetRepo = checkedRepo || repo;
    const markdown = buildDepHealthMarkdown(report, targetRepo);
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

  const renderBehindBadge = (behind) => {
    if (!behind) return <span className="text-xs text-white/40">Up to date</span>;
    if (behind === 'major') {
      return (
        <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium bg-orange-500/20 text-orange-300 border border-orange-500/30">
          ⚠️ Major
        </span>
      );
    }
    if (behind === 'minor') {
      return <Badge type="warning">Minor</Badge>;
    }
    return <Badge type="info">Patch</Badge>;
  };

  return (
    <PageShell
      title="📦 Dependency Health"
      subtitle="Audit repository manifests for CVEs, outdated packages, unmaintained dependencies, and license gaps"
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
              perfMarkName="dep-health-repos-dropdown-render"
            />
            {fieldErrors.repo && (
              <p role="alert" className="text-xs text-red-300 mt-1.5">{fieldErrors.repo}</p>
            )}
          </div>
          <div>
            <label htmlFor="dep-health-branch-input" className="text-xs text-white/40 mb-1 block">
              Branch (optional)
            </label>
            <input
              id="dep-health-branch-input"
              type="text"
              placeholder="Default branch"
              value={branch}
              onChange={(e) => setBranch(e.target.value)}
              className="glass-input w-full"
            />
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
          <span>Include AI top actions summary</span>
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
            AI summary disabled — running deterministic manifest, registry, and OSV vulnerability checks only.
          </p>
        )}

        <button
          type="button"
          onClick={() => handleCheck({ isRetry: false })}
          disabled={loading}
          className="btn-accent mt-4 disabled:opacity-50"
        >
          {loading ? 'Checking...' : 'Check Dependencies'}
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
          <ErrorNotice error={error} onRetry={() => handleCheck({ isRetry: true })} />
        </div>
      )}

      {/* Results */}
      {report && (
        <div className="space-y-6">
          {(report.partial || report.packagesCapped || report.manifestsCapped) && (
            <div
              role="status"
              className="p-4 rounded-xl border border-amber-400/30 bg-amber-500/10 text-amber-200 text-sm"
            >
              <strong className="font-semibold">Partial dependency scan</strong> —{' '}
              {report.partialMessage ||
                (report.manifestsCapped || report.packagesCapped
                  ? `${report.manifestsCapped ? 'Manifest limit reached. ' : ''}${report.packagesCapped ? 'Package audit cap reached; showing highest-priority dependencies.' : ''}`
                  : 'Scan results are partial to stay within free-tier limits.')}
            </div>
          )}

          {report.aiStatus === 'unavailable' && (
            <div
              role="status"
              className="p-4 rounded-xl border border-blue-400/30 bg-blue-500/10 text-blue-200 text-sm"
            >
              {report.aiMessage || 'AI summary unavailable — showing deterministic dependency audit results.'}
            </div>
          )}

          {/* Overview Row */}
          <div className="grid grid-cols-1 md:grid-cols-3 gap-6">
            <GlassCard className="flex flex-col items-center justify-center gap-3">
              <HealthScoreGauge score={healthScore} gradeMeta={gradeMeta} />
              <span className={`px-2.5 py-1 rounded-lg border text-xs font-semibold ${gradeMeta.colorClass}`}>
                {gradeMeta.label}
              </span>
            </GlassCard>

            <GlassCard className="md:col-span-2 flex flex-col justify-between">
              <div>
                <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
                  <h3 className="text-lg font-semibold text-white">Dependency Summary</h3>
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

                <div className="grid grid-cols-2 sm:grid-cols-5 gap-3 mb-4">
                  <div className="p-3 rounded-xl bg-white/5 border border-white/5">
                    <div className="text-2xl font-bold text-red-400">{counts.vulnerable}</div>
                    <div className="text-xs text-white/50">Vulnerable</div>
                  </div>
                  <div className="p-3 rounded-xl bg-white/5 border border-white/5">
                    <div className="text-2xl font-bold text-yellow-400">{counts.outdated}</div>
                    <div className="text-xs text-white/50">Outdated</div>
                  </div>
                  <div className="p-3 rounded-xl bg-white/5 border border-white/5">
                    <div className="text-2xl font-bold text-orange-400">{counts.deprecated}</div>
                    <div className="text-xs text-white/50">Deprecated</div>
                  </div>
                  <div className="p-3 rounded-xl bg-white/5 border border-white/5">
                    <div className="text-2xl font-bold text-amber-300">{counts.unmaintained}</div>
                    <div className="text-xs text-white/50">Unmaintained (&gt;24m)</div>
                  </div>
                  <div className="p-3 rounded-xl bg-white/5 border border-white/5 col-span-2 sm:col-span-1">
                    <div className="text-2xl font-bold text-white/70">{counts.unknownLicense}</div>
                    <div className="text-xs text-white/50">Unknown License</div>
                  </div>
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-3 text-xs text-white/40 pt-2 border-t border-white/5">
                <span>{packages.length} packages audited</span>
                {report.branch && (
                  <>
                    <span>•</span>
                    <span>Branch: {report.branch}</span>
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

          {/* AI Top 5 Actions */}
          {aiActions.length > 0 && (
            <GlassCard>
              <h3 className="text-lg font-semibold text-white mb-3">AI Top Recommended Actions</h3>
              <ol className="space-y-2 text-sm text-white/80 list-decimal list-inside">
                {aiActions.slice(0, 5).map((item, idx) => {
                  const text = typeof item === 'string'
                    ? item
                    : item?.action || item?.recommendation || item?.title || '';
                  return (
                    <li key={idx} className="leading-relaxed">
                      {maskSensitiveSnippet(text)}
                    </li>
                  );
                })}
              </ol>
            </GlassCard>
          )}

          {/* Packages Table */}
          <GlassCard>
            <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
              <h3 className="text-lg font-semibold text-white">
                Packages ({packages.length})
              </h3>
              <span className="text-xs text-white/40">Sorted highest risk first</span>
            </div>

            {packages.length === 0 ? (
              <EmptyState
                icon="📦"
                title="No dependencies found"
                message="No supported dependency manifests (e.g., package.json, requirements.txt, pyproject.toml) were found in this repository."
              />
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-left border-collapse text-sm">
                  <thead>
                    <tr className="border-b border-white/10 text-xs uppercase tracking-wider text-white/40">
                      <th className="py-3 pr-4">Package</th>
                      <th className="py-3 pr-4">Current</th>
                      <th className="py-3 pr-4">Latest</th>
                      <th className="py-3 pr-4">Behind</th>
                      <th className="py-3 pr-4">Vulnerabilities</th>
                      <th className="py-3 pr-4">Fixed</th>
                      <th className="py-3 pr-4">License</th>
                      <th className="py-3 pr-4">Maintenance</th>
                      <th className="py-3">Suggested Upgrade</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-white/5">
                    {packages.map((pkg) => (
                      <tr key={pkg.id} className="hover:bg-white/[0.02] transition-colors">
                        <td className="py-3 pr-4 font-medium text-white">
                          <div>{maskSensitiveSnippet(pkg.name)}</div>
                          {pkg.manifest && (
                            <div className="text-xs font-mono text-white/40">{pkg.manifest}</div>
                          )}
                          {pkg.warning && (
                            <div className="text-xs text-amber-300/90 mt-0.5">{maskSensitiveSnippet(pkg.warning)}</div>
                          )}
                        </td>
                        <td className="py-3 pr-4 font-mono text-xs text-white/70">{pkg.current}</td>
                        <td className="py-3 pr-4 font-mono text-xs text-white/70">{pkg.latest}</td>
                        <td className="py-3 pr-4">{renderBehindBadge(pkg.behind)}</td>
                        <td className="py-3 pr-4">
                          {pkg.vulnerabilities.length > 0 ? (
                            <div className="flex flex-wrap gap-1">
                              {pkg.vulnerabilities.map((id) => (
                                <span
                                  key={id}
                                  className="px-2 py-0.5 rounded bg-red-500/15 border border-red-500/30 text-red-300 font-mono text-xs"
                                >
                                  {id}
                                </span>
                              ))}
                            </div>
                          ) : (
                            <span className="text-xs text-white/40">None</span>
                          )}
                        </td>
                        <td className="py-3 pr-4 font-mono text-xs text-green-300">
                          {pkg.fixedVersion || '—'}
                        </td>
                        <td className="py-3 pr-4 text-xs text-white/70">{pkg.license}</td>
                        <td className="py-3 pr-4 text-xs">
                          <span
                            className={
                              pkg.isDeprecated
                                ? 'text-red-300'
                                : pkg.isUnmaintained
                                  ? 'text-amber-300'
                                  : 'text-white/60'
                            }
                          >
                            {pkg.maintenance}
                          </span>
                        </td>
                        <td className="py-3 font-mono text-xs text-accent">
                          {maskSensitiveSnippet(pkg.suggestedUpgrade)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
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
          icon="📦"
          title="Check dependency health"
          message="Select a repository (and optional branch) to inspect package versions, vulnerabilities, licenses, and maintenance status."
        />
      )}
    </PageShell>
  );
}
