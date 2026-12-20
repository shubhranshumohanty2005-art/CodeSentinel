// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import { useCallback, useEffect, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { listRepos, connectRepo, disconnectRepo } from '../api/client';
import { getIdToken } from '../firebase';
import { useAuth } from './useAuth';
import { queryClient, clearPersistedQueryCache, RQ_STORAGE_KEY } from '../queryClient';
import { markPerf, measurePerf } from '../utils/perf';

const REPOS_STALE_TIME = 5 * 60 * 1000; // 5 minutes
const REPOS_GC_TIME = 30 * 60 * 1000;   // 30 minutes

export function reposQueryKey(uid) {
  return ['repos', uid || 'anonymous'];
}

export function isNetworkOrOfflineError(err) {
  if (!err) return false;
  if (err.code === 'OFFLINE' || err.code === 'ERR_NETWORK' || err.code === 'ECONNABORTED') {
    return true;
  }
  if (typeof err.status === 'number' && err.status > 0) {
    return false;
  }
  return /network error|failed to fetch|load failed|offline|networkerror/i.test(String(err.message || ''));
}

function readCachedReposSnapshot(uid) {
  if (!uid || typeof window === 'undefined' || !window.localStorage) return null;
  try {
    const raw = window.localStorage.getItem(RQ_STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    const queries = parsed?.clientState?.queries;
    if (!Array.isArray(queries)) return null;
    const match = queries.find(
      (q) =>
        Array.isArray(q?.queryKey) &&
        q.queryKey[0] === 'repos' &&
        q.queryKey[1] === uid &&
        q?.state?.status === 'success' &&
        Array.isArray(q?.state?.data)
    );
    if (!match) return null;
    const updatedAt = Number(match.state.dataUpdatedAt) || 0;
    if (updatedAt > 0 && Date.now() - updatedAt > REPOS_GC_TIME) {
      return null;
    }
    return { repos: match.state.data, dataUpdatedAt: updatedAt || undefined };
  } catch {
    return null;
  }
}

async function fetchReposList() {
  markPerf('repos-fetch-start');
  const res = await listRepos();
  const repos = res.data?.repos || [];
  measurePerf('repos-fetch', 'repos-fetch-start', 'repos-fetch-end');
  return repos;
}

export function prefetchRepos(uid) {
  if (!uid) return Promise.resolve(null);
  return queryClient.prefetchQuery({
    queryKey: reposQueryKey(uid),
    queryFn: fetchReposList,
    staleTime: REPOS_STALE_TIME,
    gcTime: REPOS_GC_TIME,
  });
}

export function clearReposCache() {
  clearPersistedQueryCache();
}

export function useRepos() {
  const { user } = useAuth();
  const rqClient = useQueryClient();
  const queryKey = reposQueryKey(user?.uid);

  const [isOnline, setIsOnline] = useState(() =>
    typeof navigator !== 'undefined' && typeof navigator.onLine === 'boolean'
      ? navigator.onLine
      : true
  );
  const [reposAuthError, setReposAuthError] = useState(null);

  useEffect(() => {
    setReposAuthError(null);
  }, [user?.uid]);

  useEffect(() => {
    if (typeof window === 'undefined') return undefined;
    const handleOnline = () => setIsOnline(true);
    const handleOffline = () => setIsOnline(false);
    window.addEventListener('online', handleOnline);
    window.addEventListener('offline', handleOffline);
    return () => {
      window.removeEventListener('online', handleOnline);
      window.removeEventListener('offline', handleOffline);
    };
  }, []);

  const cachedSnapshot = user?.uid ? readCachedReposSnapshot(user.uid) : null;

  const queryFn = useCallback(async () => {
    try {
      const repos = await fetchReposList();
      setReposAuthError(null);
      return repos;
    } catch (err) {
      if (
        err?.reconnect ||
        err?.authExpired ||
        err?.status === 401 ||
        err?.code === 'GITHUB_TOKEN_EXPIRED' ||
        err?.code === 'GITHUB_TOKEN_MISSING'
      ) {
        setReposAuthError(err);
      }
      throw err;
    }
  }, []);

  const {
    data,
    isLoading,
    isFetching,
    isStale: queryIsStale,
    fetchStatus,
    dataUpdatedAt,
    error,
    refetch,
  } = useQuery({
    queryKey,
    queryFn,
    enabled: Boolean(user?.uid) && !reposAuthError,
    staleTime: REPOS_STALE_TIME,
    gcTime: REPOS_GC_TIME,
    initialData: cachedSnapshot?.repos,
    initialDataUpdatedAt: cachedSnapshot?.dataUpdatedAt,
    retry: (failureCount, err) => {
      if (typeof navigator !== 'undefined' && navigator.onLine === false) return false;
      if (err?.status && err.status >= 400 && err.status < 500) return false;
      return failureCount < 1;
    },
  });

  const repos = reposAuthError ? [] : (data || []);
  const isOffline = !isOnline || isNetworkOrOfflineError(error);
  const isStale = Boolean(
    isOffline ||
    (repos.length > 0 && error) ||
    fetchStatus === 'paused' ||
    (repos.length > 0 && queryIsStale)
  );

  const connect = useCallback(async (repoId, fullName) => {
    await connectRepo(repoId, fullName);
    rqClient.setQueryData(queryKey, (prev = []) =>
      prev.map((r) => (r.id === repoId ? { ...r, connected: true } : r))
    );
  }, [rqClient, queryKey]);

  const disconnect = useCallback(async (repoId) => {
    await disconnectRepo(repoId);
    rqClient.setQueryData(queryKey, (prev = []) =>
      prev.map((r) => (r.id === repoId ? { ...r, connected: false } : r))
    );
  }, [rqClient, queryKey]);

  const retryRepos = useCallback(async () => {
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
      return null;
    }
    setReposAuthError(null);
    await getIdToken(true).catch(() => null);
    return refetch();
  }, [refetch]);

  const offlineNoCacheError =
    !isOnline && repos.length === 0 && !isLoading && !error && !reposAuthError
      ? {
          message: 'You are offline. Connect to the internet to load your repositories.',
          code: 'OFFLINE',
          isOffline: true,
        }
      : null;

  const effectiveErrorDetails = reposAuthError || error || offlineNoCacheError || null;
  const effectiveError = effectiveErrorDetails?.message || (effectiveErrorDetails ? 'Failed to load repos' : null);

  return {
    repos,
    loading: isLoading && repos.length === 0 && !reposAuthError,
    isFetching,
    isOffline,
    isStale,
    dataUpdatedAt,
    error: effectiveError,
    errorDetails: effectiveErrorDetails,
    fetchRepos: retryRepos,
    connect,
    disconnect,
  };
}
