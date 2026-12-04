import { useCallback } from 'react';
import { listRepos, connectRepo, disconnectRepo } from '../api/client';
import { useAuth } from './useAuth';
import { useQueryCache, prefetchQuery, setQueryData, clearQueryCache } from './useQueryCache';
import { markPerf, measurePerf } from '../utils/perf';

const REPOS_STALE_TIME = 5 * 60 * 1000;  // 5 minutes
const REPOS_GC_TIME = 30 * 60 * 1000;    // 30 minutes

export function reposQueryKey(uid) {
  return ['repos', uid || 'anonymous'];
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
  return prefetchQuery(reposQueryKey(uid), fetchReposList, {
    staleTime: REPOS_STALE_TIME,
    gcTime: REPOS_GC_TIME,
  });
}

export function clearReposCache() {
  clearQueryCache('"repos"');
}

export function useRepos() {
  const { user } = useAuth();
  const queryKey = reposQueryKey(user?.uid);

  const { data, isLoading, isFetching, error, refetch } = useQueryCache(
    queryKey,
    fetchReposList,
    {
      enabled: Boolean(user?.uid),
      staleTime: REPOS_STALE_TIME,
      gcTime: REPOS_GC_TIME,
    }
  );

  const repos = data || [];

  const connect = useCallback(async (repoId, fullName) => {
    await connectRepo(repoId, fullName);
    setQueryData(queryKey, (prev = []) =>
      prev.map((r) => (r.id === repoId ? { ...r, connected: true } : r))
    );
  }, [queryKey]);

  const disconnect = useCallback(async (repoId) => {
    await disconnectRepo(repoId);
    setQueryData(queryKey, (prev = []) =>
      prev.map((r) => (r.id === repoId ? { ...r, connected: false } : r))
    );
  }, [queryKey]);

  return {
    repos,
    loading: isLoading && repos.length === 0,
    isFetching,
    error,
    fetchRepos: refetch,
    connect,
    disconnect,
  };
}
