// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { RepoDropdownSkeleton } from './SkeletonLoader';
import ErrorNotice from './ErrorNotice';
import { useAuth } from '../../hooks/useAuth';
import { markOnce } from '../../utils/perf';
import { formatWakeProgress, subscribeWakeState } from '../../utils/coldStart';

export default function RepoSelect({
  repos = [],
  loading = false,
  error = null,
  errorDetails = null,
  isOffline = false,
  isStale = false,
  onRetry,
  value = '',
  onChange,
  placeholder = 'Select a repository...',
  className = 'glass-input w-full',
  perfMarkName,
}) {
  const { oauthScope, login } = useAuth();
  const [wakeMessage, setWakeMessage] = useState(null);
  const [wakeMeta, setWakeMeta] = useState(null);
  const [browserOnline, setBrowserOnline] = useState(() =>
    typeof navigator !== 'undefined' && typeof navigator.onLine === 'boolean'
      ? navigator.onLine
      : true
  );

  useEffect(
    () =>
      subscribeWakeState((message, meta) => {
        setWakeMessage(message);
        setWakeMeta(meta || null);
      }),
    []
  );

  const wakeLabel = wakeMessage
    ? formatWakeProgress({
        attempt: wakeMeta?.attempt,
        maxAttempts: wakeMeta?.maxAttempts,
      })
    : null;

  useEffect(() => {
    if (typeof window === 'undefined') return undefined;
    const handleOnline = () => setBrowserOnline(true);
    const handleOffline = () => setBrowserOnline(false);
    window.addEventListener('online', handleOnline);
    window.addEventListener('offline', handleOffline);
    return () => {
      window.removeEventListener('online', handleOnline);
      window.removeEventListener('offline', handleOffline);
    };
  }, []);

  useEffect(() => {
    if (perfMarkName && !loading) {
      markOnce(perfMarkName);
    }
  }, [perfMarkName, loading, repos.length]);

  const errObj = errorDetails || (error ? { message: error } : null);
  const isAuthOrOrgError = Boolean(
    errObj &&
      (errObj.reconnect ||
        errObj.authExpired ||
        errObj.status === 401 ||
        errObj.status === 403 ||
        errObj.code === 'GITHUB_TOKEN_EXPIRED' ||
        errObj.code === 'GITHUB_TOKEN_MISSING' ||
        errObj.code === 'GITHUB_ORG_APPROVAL_REQUIRED' ||
        String(errObj.code || '').startsWith('AUTH_'))
  );
  const effectiveOffline =
    Boolean(isOffline) ||
    !browserOnline ||
    errObj?.code === 'OFFLINE' ||
    errObj?.code === 'ERR_NETWORK' ||
    errObj?.code === 'ECONNABORTED';

  if (loading && repos.length === 0) {
    return (
      <div className={className}>
        <RepoDropdownSkeleton />
        {wakeLabel && (
          <p role="status" className="text-xs text-cyan-300/90 mt-1.5">
            {wakeLabel}
          </p>
        )}
      </div>
    );
  }

  if (isAuthOrOrgError) {
    return <ErrorNotice error={errObj} onRetry={onRetry} compact />;
  }

  if (wakeLabel && repos.length === 0) {
    return (
      <div className={className}>
        <RepoDropdownSkeleton />
        <p role="status" className="text-xs text-cyan-300/90 mt-1.5">
          {wakeLabel}
        </p>
      </div>
    );
  }

  if (repos.length > 0) {
    const showStaleIndicator = !wakeMessage && (effectiveOffline || Boolean(errObj) || Boolean(isStale));
    return (
      <div>
        <select
          value={value}
          onChange={(e) => onChange(e.target.value)}
          className={className}
        >
          <option value="">{placeholder}</option>
          {repos.map((r) => (
            <option key={r.id} value={r.full_name}>
              {r.full_name}{r.private ? ' (private)' : ''}
            </option>
          ))}
        </select>
        {wakeLabel && (
          <p role="status" className="text-xs text-cyan-300/90 mt-1.5">
            {wakeLabel}
          </p>
        )}
        {showStaleIndicator && (
          <div
            role="status"
            data-testid="repos-stale-indicator"
            className="mt-1.5 flex items-center justify-between gap-2 rounded-lg border border-amber-400/30 bg-amber-500/10 px-2.5 py-1.5 text-xs text-amber-200"
          >
            <span>
              {effectiveOffline
                ? 'Offline — showing cached repositories.'
                : 'Showing cached repositories (unable to refresh).'}
            </span>
            {onRetry && (
              <button
                type="button"
                onClick={onRetry}
                className="text-amber-100 hover:underline font-medium shrink-0"
              >
                Retry
              </button>
            )}
          </div>
        )}
      </div>
    );
  }

  if (errObj || effectiveOffline) {
    return (
      <ErrorNotice
        error={
          errObj || {
            message: 'You are offline. Connect to the internet to load your repositories.',
            code: 'OFFLINE',
          }
        }
        onRetry={onRetry}
        compact
      />
    );
  }

  return (
    <div className="p-3 rounded-xl border border-white/10 bg-white/5 text-xs text-white/60 space-y-2">
      <p>No accessible GitHub repositories found for this account.</p>
      <div className="flex flex-wrap gap-2 items-center">
        {oauthScope === 'public_repo' && (
          <button
            type="button"
            onClick={() => login('repo')}
            className="text-accent hover:underline font-medium"
          >
            Include private repos (grant `repo` scope)
          </button>
        )}
        <Link to="/connect-repo" className="text-white/50 hover:text-white underline">
          Manage connections
        </Link>
      </div>
    </div>
  );
}
