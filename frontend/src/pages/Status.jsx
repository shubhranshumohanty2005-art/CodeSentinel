// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useEffect, useState } from 'react';
import PageShell from '../components/layout/PageShell';
import GlassCard from '../components/layout/GlassCard';
import { getDeepHealth, getServiceStatus } from '../api/client';
import { formatWakeProgress, subscribeWakeState } from '../utils/coldStart';
import { getPublicStatusPageUrl } from '../utils/statusConfig';

export default function Status() {
  const [health, setHealth] = useState(null);
  const [statusData, setStatusData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [lastCheckedAt, setLastCheckedAt] = useState(null);
  const [wakeMessage, setWakeMessage] = useState(null);
  const [wakeMeta, setWakeMeta] = useState(null);

  useEffect(
    () =>
      subscribeWakeState((message, meta) => {
        setWakeMessage(message);
        setWakeMeta(meta || null);
      }),
    []
  );

  const publicStatusPageUrl = getPublicStatusPageUrl();

  const loadStatus = async () => {
    setLoading(true);
    setError(null);
    try {
      const [hRes, sRes] = await Promise.all([
        getDeepHealth(),
        getServiceStatus(),
      ]);
      setHealth(hRes.data);
      setStatusData(sRes.data);
    } catch (e) {
      setError(e.message || 'Could not reach backend status endpoint.');
    } finally {
      setLastCheckedAt(new Date());
      setLoading(false);
    }
  };

  useEffect(() => {
    document.title = 'System Status — CodeSentinel';
    loadStatus();
  }, []);

  const aiStatus = statusData?.ai;
  const openCircuits = Array.isArray(aiStatus?.open_circuits) ? aiStatus.open_circuits : [];
  const isQuotaExhausted = Boolean(
    aiStatus?.quota_exhausted ||
      (aiStatus?.daily_budget > 0 && (aiStatus?.daily_used ?? 0) >= aiStatus?.daily_budget)
  );
  const usage = statusData?.usage;
  const protectiveMode = Boolean(usage?.protective_mode);
  const usageWarning =
    typeof usage?.warning === 'string'
      ? usage.warning.trim()
      : usage?.warning
        ? 'Usage is approaching free-tier service limits; protective throttling may be active.'
        : '';

  return (
    <PageShell title="🟢 System Status" subtitle="Live backend health, dependency checks, and aggregate usage">
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3 text-xs text-white/50">
          <span>
            Last health check:{' '}
            <span className="font-mono text-white/75">
              {lastCheckedAt ? lastCheckedAt.toLocaleString() : loading ? 'Checking...' : '—'}
            </span>
          </span>
          {statusData?.version && (
            <span className="rounded-md border border-white/10 bg-white/5 px-2 py-0.5 font-mono text-white/70">
              {`v${statusData.version}`}
            </span>
          )}
        </div>
        <div className="flex items-center gap-2">
          <a
            href={publicStatusPageUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="btn-ghost text-xs py-1.5 px-3"
          >
            Public status page &rarr;
          </a>
          <button onClick={loadStatus} disabled={loading} className="btn-ghost text-xs py-1.5 px-3">
            {loading ? 'Checking...' : 'Refresh'}
          </button>
        </div>
      </div>

      {wakeMessage && (
        <GlassCard className="mb-6 border-cyan-400/30 bg-cyan-500/5">
          <div role="status" aria-live="polite" className="flex items-center gap-3 text-sm text-cyan-200">
            <div
              aria-hidden="true"
              className="w-4 h-4 shrink-0 border-2 border-cyan-400/30 border-t-cyan-300 rounded-full animate-spin"
            />
            <p>{formatWakeProgress({ attempt: wakeMeta?.attempt, maxAttempts: wakeMeta?.maxAttempts })}</p>
          </div>
        </GlassCard>
      )}

      {error && !wakeMessage && !loading && (
        <GlassCard className="mb-6 border-red-500/30">
          <p className="text-red-400 text-sm">{error}</p>
        </GlassCard>
      )}

      {(protectiveMode || usageWarning) && (
        <GlassCard className="mb-6 border-amber-400/30 bg-amber-500/5">
          <div role="status" className="flex flex-col gap-1 text-sm">
            <p className="font-semibold text-amber-300">
              {protectiveMode ? 'Protective Mode Active' : 'Service Usage Warning'}
            </p>
            <p className="text-xs text-amber-200/90">
              {usageWarning ||
                'Protective mode is active to stay within free-tier infrastructure limits. Cached reports remain available while new heavy jobs may be throttled.'}
            </p>
          </div>
        </GlassCard>
      )}

      <div className="grid grid-cols-1 md:grid-cols-3 gap-6 mb-6">
        <GlassCard>
          <p className="text-xs uppercase tracking-wider text-white/40 mb-1">API Status</p>
          <p className="text-xl font-bold text-white capitalize">
            {health?.status || (loading ? 'Checking...' : 'Unknown')}
          </p>
        </GlassCard>

        <GlassCard>
          <p className="text-xs uppercase tracking-wider text-white/40 mb-1">Redis Cache</p>
          <p className="text-xl font-bold text-white">
            {health?.checks?.redis?.status || '—'}
            {health?.checks?.redis?.latency_ms != null && (
              <span className="text-xs font-normal text-white/40 ml-2">
                ({health.checks.redis.latency_ms} ms)
              </span>
            )}
          </p>
        </GlassCard>

        <GlassCard>
          <p className="text-xs uppercase tracking-wider text-white/40 mb-1">Firebase Auth / DB</p>
          <p className="text-xl font-bold text-white">
            {health?.checks?.firebase?.status || '—'}
            {health?.checks?.firebase?.latency_ms != null && (
              <span className="text-xs font-normal text-white/40 ml-2">
                ({health.checks.firebase.latency_ms} ms)
              </span>
            )}
          </p>
        </GlassCard>
      </div>

      {statusData && (
        <GlassCard>
          <h3 className="text-base font-semibold text-white mb-4">AI Guardrails &amp; Daily Usage (Anonymous)</h3>
          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-4 text-sm">
            <div>
              <p className="text-xs text-white/40">AI Pipeline</p>
              <p className="font-semibold text-white">{aiStatus?.enabled ? 'Active' : 'Paused'}</p>
            </div>
            <div>
              <p className="text-xs text-white/40">AI Quota</p>
              <p className={`font-semibold ${isQuotaExhausted ? 'text-amber-300' : 'text-emerald-300'}`}>
                {isQuotaExhausted ? 'Exhausted' : 'Available'}
              </p>
            </div>
            <div>
              <p className="text-xs text-white/40">Open Circuits</p>
              <p className={`font-semibold ${openCircuits.length > 0 ? 'text-amber-300' : 'text-emerald-300'}`}>
                {openCircuits.length > 0 ? openCircuits.join(', ') : 'None'}
              </p>
            </div>
            <div>
              <p className="text-xs text-white/40">Daily Budget Used</p>
              <p className="font-semibold text-white">
                {aiStatus?.daily_used ?? 0} / {aiStatus?.daily_budget ?? 0}
              </p>
            </div>
            <div>
              <p className="text-xs text-white/40">Signups Today</p>
              <p className="font-semibold text-white">{statusData.metrics?.signups_today ?? 0}</p>
            </div>
            <div>
              <p className="text-xs text-white/40">Analyses Today</p>
              <p className="font-semibold text-white">{statusData.metrics?.analyses_today ?? 0}</p>
            </div>
          </div>
          {openCircuits.length > 0 && (
            <div
              role="status"
              className="mt-4 rounded-xl border border-amber-400/30 bg-amber-500/10 p-3 text-xs text-amber-200"
            >
              {`Circuit breaker temporarily open for: ${openCircuits.join(', ')}. AI requests automatically fail over to healthy providers in the fallback chain.`}
            </div>
          )}
          {isQuotaExhausted && (
            <div
              role="status"
              className="mt-4 rounded-xl border border-amber-400/30 bg-amber-500/10 p-3 text-xs text-amber-200"
            >
              Free AI quota exhausted for this window — new AI analyses pause temporarily during peak
              demand and resume automatically after reset or cooldown. Existing cached reports and
              repository views remain available.
            </div>
          )}
          <p className="mt-4 text-xs text-white/45">
            Hosting note: runs on free-tier infrastructure (Render Free sleeps after 15 min idle —
            first request after idle takes ~30–60s to wake).
          </p>
          <div className="mt-6 pt-4 border-t border-white/10 text-xs text-white/40 flex items-center justify-between">
            <span>
              Feedback or bug report?
              {statusData.version && (
                <span className="ml-2 font-mono text-white/50">{`v${statusData.version}`}</span>
              )}
            </span>
            <a
              href="https://github.com/shubhranshumohanty2005-art/CodeSentinel/issues/new"
              target="_blank"
              rel="noopener noreferrer"
              className="text-accent hover:underline"
            >
              Open a GitHub Issue &rarr;
            </a>
          </div>
        </GlassCard>
      )}
    </PageShell>
  );
}
