import { useEffect, useState } from 'react';
import PageShell from '../components/layout/PageShell';
import GlassCard from '../components/layout/GlassCard';
import { getDeepHealth, getServiceStatus } from '../api/client';

export default function Status() {
  const [health, setHealth] = useState(null);
  const [statusData, setStatusData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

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
      setLoading(false);
    }
  };

  useEffect(() => {
    document.title = 'System Status — CodeSentinel';
    loadStatus();
  }, []);

  return (
    <PageShell title="🟢 System Status" subtitle="Live backend health, dependency checks, and aggregate usage">
      <div className="mb-4 flex justify-end">
        <button onClick={loadStatus} disabled={loading} className="btn-ghost text-xs py-1.5 px-3">
          {loading ? 'Checking...' : 'Refresh'}
        </button>
      </div>

      {error && (
        <GlassCard className="mb-6 border-red-500/30">
          <p className="text-red-400 text-sm">{error}</p>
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
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-4 text-sm">
            <div>
              <p className="text-xs text-white/40">AI Pipeline</p>
              <p className="font-semibold text-white">{statusData.ai?.enabled ? 'Active' : 'Paused'}</p>
            </div>
            <div>
              <p className="text-xs text-white/40">Signups Today</p>
              <p className="font-semibold text-white">{statusData.metrics?.signups_today ?? 0}</p>
            </div>
            <div>
              <p className="text-xs text-white/40">Analyses Today</p>
              <p className="font-semibold text-white">{statusData.metrics?.analyses_today ?? 0}</p>
            </div>
            <div>
              <p className="text-xs text-white/40">Daily Budget Used</p>
              <p className="font-semibold text-white">
                {statusData.ai?.daily_used ?? 0} / {statusData.ai?.daily_budget ?? 0}
              </p>
            </div>
          </div>
          {(statusData.ai?.quota_exhausted ||
            (statusData.ai?.daily_budget > 0 &&
              (statusData.ai?.daily_used ?? 0) >= statusData.ai?.daily_budget)) && (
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
                <span className="ml-2 font-mono text-white/50">v{statusData.version}</span>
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
